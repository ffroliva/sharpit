"""Paired on/off timing for the overhead budget tests: what capture adds, and how noisy the measurement was."""

from __future__ import annotations

import contextlib
import json
import os
import statistics
import sys
import textwrap
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from types import FrameType

import pytest

import sharpit
from sharpit.engine.capture.activity_feed import render_feed
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.settings import load_settings

FEED_READ_SECONDS = 0.050  # the cadence lane 3.14's debounce must keep: one Live Activity read every 50 ms


@dataclass(frozen=True)
class Paired:
    off: list[float]
    on: list[float]

    @property
    def overhead(self) -> float:
        """Fastest "on" round minus fastest "off" round: contention only ever slows a round down."""
        return min(self.on) - min(self.off)

    @property
    def noise(self) -> float:
        """How far the fastest round moves between the first and second half of the run, on the less stable side.

        The overhead is a difference of minimums, so its uncertainty is how much a minimum depends on which rounds were
        timed: a busy stretch moves it, a wide but steady spread of single rounds (many short rounds) does not.
        """
        return max(_split_half_gap(side) for side in (self.off, self.on))

    def report(self, unit: str, scale: float) -> str:
        def side(rounds: list[float]) -> str:
            low, mid, high = (v / scale for v in (min(rounds), statistics.median(rounds), max(rounds)))
            return f"min {low:.3f} median {mid:.3f} max {high:.3f}"

        return (
            f"overhead {self.overhead / scale:.3f} {unit}, noise {self.noise / scale:.3f} {unit}; "
            f"off {side(self.off)}; on {side(self.on)}"
        )


def _split_half_gap(rounds: list[float]) -> float:
    half = len(rounds) // 2
    return abs(min(rounds[:half]) - min(rounds[half:])) if half else 0.0


def check_budget(name: str, result: Paired, budget: float, unit: str, scale: float) -> None:
    """Assert ``result`` is within ``budget`` and leave a record either way.

    On CI every run appends a row to the job summary, so the overhead and the noise can be compared across runs. A
    failure whose noise is as large as the margin to the budget is the signature of a busy machine, not a slower hook:
    docs/development/overhead-budgets.md says how to tell the two apart.
    """
    verdict = "ok" if result.overhead <= budget else "OVER"
    if log := os.environ.get("SHARPIT_OVERHEAD_LOG"):  # scripts/dev/overhead_check.py reads this, one JSON per line
        record = {"name": name, "verdict": verdict, "budget": budget, "overhead": result.overhead}
        record |= {"noise": result.noise, "off": result.off, "on": result.on, "unit": unit, "scale": scale}
        with open(log, "a", encoding="utf-8") as out:
            out.write(json.dumps(record) + "\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(
                f"| overhead budget | {name} | {verdict} | {result.overhead / scale:.3f} {unit} "
                f"| {budget / scale:.3f} {unit} | {result.noise / scale:.3f} {unit} |\n"
            )
    over = result.overhead - budget
    suspect = " The overshoot is within the noise: suspect a busy machine." if result.noise >= over else ""
    assert result.overhead <= budget, (
        f"{name}: {result.report(unit, scale)}; budget {budget / scale:.3f} {unit}.{suspect} "
        "Never raise the budget to pass: docs/development/overhead-budgets.md"
    )


def isolated_python(code: str) -> list[str]:
    """Command line for an isolated ``-I`` child that still imports this process's ``sharpit`` package first."""
    assert sharpit.__file__ is not None
    root = os.path.dirname(os.path.dirname(os.path.abspath(sharpit.__file__)))
    return [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {root!r})\n{textwrap.dedent(code)}"]


def skip_under_coverage() -> None:
    """Skip a timing while coverage traces; the budget step of the same job repeats its file without coverage.

    ``paired`` calls it. A module that times its rounds in a child process calls it before it starts the child.
    """
    coverage = sys.modules.get("coverage")
    if coverage is not None and coverage.Coverage.current() is not None:
        pytest.skip("timing is meaningless under the coverage tracer; the budget steps enforce it without coverage")


def check_wall_budget(name: str, seconds: float, budget: float) -> None:
    """Assert an absolute wall time is within ``budget`` seconds; ``tests/_shard.py`` runs its file with the budgets.

    A wall time is meaningless under the coverage tracer (as for ``paired``) and beside busy xdist workers, so the file
    runs alone in each leg's ``-n 0`` budget step and the coverage leg skips the assertion.
    """
    skip_under_coverage()
    verdict = "ok" if seconds <= budget else "OVER"
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"| wall budget | {name} | {verdict} | {seconds * 1000:.0f} ms | {budget * 1000:.0f} ms | |\n")
    assert seconds <= budget, (
        f"{name}: {seconds * 1000:.0f} ms against {budget * 1000:.0f} ms. "
        "Never raise the budget to pass: docs/development/overhead-budgets.md"
    )


def paired(off: Callable[[], float], on: Callable[[], float], rounds: int) -> Paired:
    """Time ``rounds`` rounds of each side; each callable runs one round and returns its time per operation.

    The sides alternate, so a machine that slows down for a while slows both alike, and the side that goes first
    swaps every round, so the cost of whatever runs first after a switch is not always charged to one side.
    """
    skip_under_coverage()
    off_rounds: list[float] = []
    on_rounds: list[float] = []
    for i in range(rounds):
        if i % 2:
            on_rounds.append(on())
            off_rounds.append(off())
        else:
            off_rounds.append(off())
            on_rounds.append(on())
    return Paired(off_rounds, on_rounds)


def python_calls(run: Callable[[], object], of_sharpit: bool = False) -> int:
    """The Python functions that one ``run`` enters: the fewest of five, since a garbage collection adds its own.

    ``of_sharpit``: only sharpit's own, a number that the versions of the other libraries do not move."""
    calls = 0
    package = os.path.dirname(sharpit.__file__) + os.sep

    def profile(frame: FrameType, event: str, arg: object) -> None:
        nonlocal calls
        calls += event == "call" and (not of_sharpit or frame.f_code.co_filename.startswith(package))

    counts: list[int] = []
    before = sys.getprofile()
    for _ in range(5):
        calls = 0
        sys.setprofile(profile)
        try:
            run()
        finally:
            sys.setprofile(before)
        counts.append(calls)
    return min(counts)


@dataclass
class FeedReader:
    reads: int = 0
    errors: list[BaseException] = field(default_factory=list[BaseException])


@contextlib.contextmanager
def feed_reader(journal: Callable[[], RuntimeJournal | None]) -> Iterator[FeedReader]:
    """A thread that renders the Live Activity feed of ``journal()`` once every 50 ms while the block runs (S22).

    ``journal`` answers ``None`` while there is nothing to read yet; only a read that completed is counted.
    """
    reader = FeedReader()
    stop = threading.Event()
    settings = load_settings({}, {})

    def run() -> None:
        while not stop.wait(FEED_READ_SECONDS):
            current = journal()
            if current is None:
                continue
            try:
                render_feed(current, settings)
            except BaseException as error:  # noqa: BLE001 - surfaced by paired_reading
                reader.errors.append(error)
                return
            reader.reads += 1

    thread = threading.Thread(target=run, name="feed-reader", daemon=True)
    thread.start()
    try:
        yield reader
    finally:
        stop.set()
        thread.join()


def paired_reading(
    journal: Callable[[], RuntimeJournal | None] | None, off: Callable[[], float], on: Callable[[], float], rounds: int
) -> Paired:
    """``paired``; with ``journal`` given, a ``feed_reader`` reads it throughout the timing and must have read."""
    if journal is None:
        return paired(off, on, rounds)
    with feed_reader(journal) as reader:
        for _ in range(5):  # a busy machine may not run the reader during a short timing: time again, with a read
            before = reader.reads
            result = paired(off, on, rounds)
            if reader.reads > before or reader.errors:
                break
    assert reader.errors == [], "the feed reader failed during the timing"
    assert reader.reads > before, "the feed reader never read during the timing: the number means nothing"
    return result
