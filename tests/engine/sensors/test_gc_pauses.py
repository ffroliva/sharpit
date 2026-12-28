"""The garbage-collection callback: what it records, what it may touch, and what a request is charged with."""

from __future__ import annotations

import gc
import importlib.util
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors import gc_pauses
from sharpit.engine.sensors.gc_pauses import CAPACITY, GcPauses

MS = 1_000_000


class Clock:
    def __init__(self) -> None:
        self.now = 1_000 * MS

    def __call__(self) -> int:
        return self.now

    def collection(self, nanos: int, generation: int = 2) -> None:
        gc_pauses._on_collection("start", {"generation": generation})
        self.now += nanos
        gc_pauses._on_collection("stop", {"generation": generation})

    def request(self, pauses: GcPauses, *collections: int, lead: int = 0) -> dict[str, Any]:
        """A request that starts, runs ``collections`` and ends, ``lead`` ns apart."""
        start = self.now
        for nanos in collections:
            self.now += lead
            self.collection(nanos)
        self.now += 1
        event: dict[str, Any] = {"startNanos": start, "durationNanos": self.now - start}
        pauses.charge(event)
        return {key: value for key, value in event.items() if key.startswith("gc")}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    """No real collection runs, so the ring holds only what a test puts there."""
    enabled = gc.isenabled()
    gc.disable()
    fake = Clock()
    monkeypatch.setattr(gc_pauses, "perf_counter_ns", fake)
    monkeypatch.setattr(gc_pauses, "THRESHOLD_NS", MS)  # the value of the next test; conftest.py puts it out of reach
    for name in ("_recorded", "_shorter", "_started", "_ended"):  # the ring outlives a test, and this clock starts over
        monkeypatch.setattr(gc_pauses, name, 0)
    yield fake
    if enabled:
        gc.enable()


@pytest.fixture
def make(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], GcPauses]]:
    made: list[GcPauses] = []
    others = gc_pauses.installed()  # an application an earlier test of this process left installed
    if others:
        gc.callbacks.remove(gc_pauses._on_collection)
    monkeypatch.setattr(gc_pauses, "_armed", set())

    def _make() -> GcPauses:
        made.append(GcPauses())
        assert made[-1].attach() is not None
        return made[-1]

    yield _make
    for pauses in made:
        pauses.detach()
    left = gc_pauses.installed()
    if others:
        gc.callbacks.append(gc_pauses._on_collection)
    assert not left


def _published(pauses: GcPauses, journal: RuntimeJournal | None = None) -> list[dict[str, Any]]:
    journal = journal or RuntimeJournal(sources=("gc",))
    pauses.publish(journal)
    return [dict(event) for event in journal.records("gc")]


def test_a_collection_of_one_millisecond_is_recorded_and_shorter_ones_only_count(
    clock: Clock, make: Callable[[], GcPauses]
) -> None:
    pauses = make()
    for _ in range(3):
        clock.collection(MS - 1, generation=0)
    clock.collection(MS, generation=2)
    clock.collection(MS - 1, generation=0)
    clock.collection(130 * MS, generation=1)

    events = _published(pauses)
    assert [event["durationNanos"] for event in events] == [MS, 130 * MS]
    assert [event["generation"] for event in events] == [2, 1]
    assert [event["shorterCollections"] for event in events] == [3, 1]


def test_the_threshold_of_an_application_is_one_millisecond() -> None:
    spec = importlib.util.spec_from_file_location("gc_pauses_as_shipped", gc_pauses.__file__)
    assert spec is not None
    assert spec.loader is not None
    shipped = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shipped)
    assert shipped.THRESHOLD_NS == 1_000_000


def test_a_real_collection_reaches_the_callback(monkeypatch: pytest.MonkeyPatch, make: Callable[[], GcPauses]) -> None:
    monkeypatch.setattr(gc_pauses, "THRESHOLD_NS", 0)
    pauses = make()
    gc.collect()
    assert 2 in [event["generation"] for event in _published(pauses)]


def test_a_pause_is_published_once_at_its_start_and_belongs_to_no_request(
    clock: Clock, make: Callable[[], GcPauses]
) -> None:
    pauses = make()
    clock.collection(5 * MS)
    journal = RuntimeJournal(sources=("gc",))
    [event] = _published(pauses, journal)
    assert event["startNanos"] == 1_000 * MS
    assert "requestId" not in event
    assert len(_published(pauses, journal)) == 1


def test_a_request_is_charged_with_the_time_every_pause_overlapped_it(
    clock: Clock, make: Callable[[], GcPauses]
) -> None:
    pauses = make()
    clock.collection(9 * MS)
    assert clock.request(pauses, 5 * MS, 2 * MS, lead=3) == {
        "gcPauses": 2, "gcPauseNanos": 7 * MS, "gcOldestGeneration": 2,
    }  # fmt: skip


def test_a_request_that_started_inside_a_pause_is_charged_with_the_rest_of_it(
    clock: Clock, make: Callable[[], GcPauses]
) -> None:
    pauses = make()
    start = clock.now + 4 * MS
    clock.collection(10 * MS)
    event: dict[str, Any] = {"startNanos": start, "durationNanos": 20 * MS}
    pauses.charge(event)
    assert event["gcPauses"] == 1
    assert event["gcPauseNanos"] == 6 * MS


def test_a_pause_after_the_answer_is_not_charged(clock: Clock, make: Callable[[], GcPauses]) -> None:
    pauses = make()
    event: dict[str, Any] = {"startNanos": clock.now, "durationNanos": MS}
    clock.now += 2 * MS
    clock.collection(5 * MS)
    pauses.charge(event)
    assert event["gcPauses"] == 0


def test_a_request_without_a_pause_is_measured_as_none(clock: Clock, make: Callable[[], GcPauses]) -> None:
    assert clock.request(make(), MS - 1) == {"gcPauses": 0}


def test_a_request_that_began_before_the_callback_is_not_measured(clock: Clock, make: Callable[[], GcPauses]) -> None:
    start = clock.now
    clock.now += 1
    pauses = make()
    clock.collection(5 * MS)
    event: dict[str, Any] = {"startNanos": start, "durationNanos": 6 * MS}
    pauses.charge(event)
    assert "gcPauses" not in event
    assert clock.request(pauses, 5 * MS)["gcPauses"] == 1


@pytest.mark.parametrize("how", ["detached", "removed by the host"])
def test_nothing_is_measured_without_the_callback(clock: Clock, make: Callable[[], GcPauses], how: str) -> None:
    pauses = make()
    if how == "detached":
        pauses.detach()
    else:
        gc.callbacks.remove(gc_pauses._on_collection)
    assert not pauses.measuring()
    assert clock.request(pauses, 5 * MS) == {}


def test_more_pauses_than_are_kept_are_a_floor_and_the_lost_ones_are_counted(
    clock: Clock, make: Callable[[], GcPauses]
) -> None:
    pauses = make()
    charged = clock.request(pauses, *([MS] * (CAPACITY + 3)))
    assert charged["gcPauses"] == CAPACITY
    assert charged["gcPausesTruncated"] is True
    journal = RuntimeJournal(sources=("gc",))
    assert len(_published(pauses, journal)) == CAPACITY
    assert journal.status()["dropped"]["gc"] == 3


def test_a_pause_that_another_thread_is_still_writing_is_not_read(clock: Clock, make: Callable[[], GcPauses]) -> None:
    """A thread can lose the interpreter lock inside the callback, after its first number and before its last."""
    pauses = make()
    start = clock.now
    for _ in range(CAPACITY):
        clock.collection(MS, generation=1)

    class _Interrupted(dict[str, int]):
        def __getitem__(self, key: str) -> int:
            slot = gc_pauses._recorded % (len(gc_pauses._ring) // gc_pauses._FIELDS) * gc_pauses._FIELDS
            for field in range(gc_pauses._FIELDS):
                gc_pauses._ring[slot + field] = 77 * MS
            raise RuntimeError("the thread stops here")

    gc_pauses._on_collection("start", {"generation": 2})
    clock.now += 5 * MS
    gc_pauses._on_collection("stop", _Interrupted())
    event: dict[str, Any] = {"startNanos": start, "durationNanos": clock.now - start}
    pauses.charge(event)
    assert event["gcPauses"] == CAPACITY
    assert event["gcPauseNanos"] == CAPACITY * MS
    assert event["gcOldestGeneration"] == 1


def test_pauses_overwritten_while_the_ring_is_read_are_left_out(clock: Clock, make: Callable[[], GcPauses]) -> None:
    make()
    for _ in range(CAPACITY):
        clock.collection(MS)
    reading = gc_pauses._latest()
    next(reading)
    for _ in range(5):
        clock.collection(MS)
    assert len(list(reading)) == CAPACITY - 1 - 5


def test_the_oldest_generation_is_the_highest_number(clock: Clock, make: Callable[[], GcPauses]) -> None:
    pauses = make()
    start = clock.now
    for generation in (1, 2, 0):
        clock.collection(MS, generation)
    event: dict[str, Any] = {"startNanos": start, "durationNanos": 3 * MS}
    pauses.charge(event)
    assert event["gcOldestGeneration"] == 2


def test_the_callback_creates_no_object_the_collector_tracks(
    make: Callable[[], GcPauses], monkeypatch: pytest.MonkeyPatch
) -> None:
    make()
    monkeypatch.setattr(gc_pauses, "THRESHOLD_NS", MS)
    info = {"generation": 2}
    enabled = gc.isenabled()
    gc.disable()
    try:
        recorded = gc_pauses._recorded
        before = gc.get_count()[0]
        for _ in range(500):
            gc_pauses._on_collection("start", info)
            gc_pauses._started -= 2 * MS
            gc_pauses._on_collection("stop", info)
        grown = gc.get_count()[0] - before
    finally:
        if enabled:
            gc.enable()
    assert gc_pauses._recorded == recorded + 500
    assert grown < 50


def test_a_collection_while_another_thread_holds_every_lock_is_recorded(
    clock: Clock, make: Callable[[], GcPauses]
) -> None:
    pauses = make()
    journal = RuntimeJournal(sources=("gc",))
    done = threading.Event()

    def _collect() -> None:
        clock.collection(5 * MS)
        done.set()

    with journal._lock, gc_pauses._lock, pauses._publishing:
        thread = threading.Thread(target=_collect, daemon=True)
        thread.start()
        finished = done.wait(5)
    assert finished
    assert journal.records("gc") == ()
    assert len(_published(pauses, journal)) == 1


def test_a_failure_in_the_callback_never_reaches_the_host(
    clock: Clock, make: Callable[[], GcPauses], monkeypatch: pytest.MonkeyPatch
) -> None:
    del clock
    make()
    seen: list[object] = []
    monkeypatch.setattr(sys, "unraisablehook", seen.append)
    monkeypatch.setattr(gc_pauses, "perf_counter_ns", None)
    gc.collect()
    assert seen == []
    assert gc_pauses.installed()


def test_two_applications_share_one_callback_until_the_last_leaves(make: Callable[[], GcPauses]) -> None:
    first, second = make(), make()
    assert gc.callbacks.count(gc_pauses._on_collection) == 1
    first.detach()
    first.detach()
    assert gc_pauses.installed()
    second.detach()
    assert not gc_pauses.installed()


def test_an_application_that_left_publishes_nothing_while_another_keeps_the_callback(
    clock: Clock, make: Callable[[], GcPauses]
) -> None:
    left, stayed = make(), make()
    clock.collection(3 * MS)  # before it left, and not yet published
    left.detach()
    clock.collection(5 * MS)
    assert _published(left) == []
    assert [event["durationNanos"] for event in _published(stayed)] == [3 * MS, 5 * MS]


FORKED = """
import os, threading, time
from sharpit.engine.sensors import gc_pauses

pauses = gc_pauses.GcPauses()
pauses.attach()

def hold():
    with gc_pauses._lock:
        held.set()
        time.sleep(0.3)

held = threading.Event()
threading.Thread(target=hold).start()
held.wait()
child = os.fork()
if child == 0:
    import signal
    signal.alarm(5)
    pauses.detach()
    os._exit(1 if gc_pauses.installed() else 0)
print(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="no fork on Windows")
def test_a_child_forked_while_another_thread_registers_can_still_leave() -> None:
    done = subprocess.run([sys.executable, "-c", FORKED], capture_output=True, text=True, timeout=30, check=False)
    assert done.stdout.strip() == "0", done.stderr


def test_a_collection_running_when_the_callback_arrives_is_not_measured(
    clock: Clock, make: Callable[[], GcPauses]
) -> None:
    make().detach()
    gc_pauses._on_collection("start", {"generation": 2})
    pauses = make()
    clock.now += 500 * MS
    gc_pauses._on_collection("stop", {"generation": 2})
    assert _published(pauses) == []


def test_pauses_of_an_earlier_arming_are_not_published(clock: Clock, make: Callable[[], GcPauses]) -> None:
    make()
    clock.collection(5 * MS)
    assert _published(make()) == []


def test_a_free_threaded_interpreter_is_not_assessed(
    monkeypatch: pytest.MonkeyPatch, make: Callable[[], GcPauses]
) -> None:
    del make  # for its clean slate
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    pauses = GcPauses()
    assert pauses.attach() is None
    assert not gc_pauses.installed()
    assert not pauses.measuring()
