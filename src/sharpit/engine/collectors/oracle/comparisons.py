"""What changed since the last read. A counter that is unknown, a gauge, a server whose start is not known and a counter
that went back give no change (port of BootUI ``OracleComparisons`` and ``OracleCounterSample``)."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from decimal import Decimal

from sharpit.engine.collectors.oracle.common import State
from sharpit.engine.collectors.oracle.dto import Change, WaitEvent

MAX_INSTANCES_PER_SOURCE = 8
QUALIFICATION = "Same instance, startup time, and container open time with non-decreasing counters."
_OPEN_WITH_THE_INSTANCE = ("0", "1")  # a database without containers, and the root container
_CUMULATIVE = frozenset(
    {
        "session logical reads",
        "physical reads",
        "db block changes",
        "consistent gets",
        "db block gets",
        "parse count (total)",
        "parse count (hard)",
        "parse count (failures)",
        "execute count",
        "session cursor cache hits",
        "user commits",
        "user rollbacks",
        "redo size",
        "sorts (memory)",
        "sorts (disk)",
        "logons cumulative",
        "enqueue waits",
        "enqueue timeouts",
        "enqueue deadlocks",
        "DB time",
        "DB CPU",
        "sql execute elapsed time",
        "parse time elapsed",
        "hard parse elapsed time",
        "PL/SQL execution elapsed time",
        "connection management call elapsed time",
        "failed parse elapsed time",
    }
)

type _Key = tuple[str | None, str | None]  # the scope, and the name of the counter or of the wait event


@dataclass
class _Baseline:
    identity: tuple[str | None, ...]
    observed_at: int
    metrics: dict[_Key, tuple[int, int]] = field(default_factory=lambda: {})  # the value, and when it was read
    waits: dict[_Key, tuple[int, float | None]] = field(default_factory=lambda: {})


def _identity(state: State) -> tuple[str | None, ...] | None:
    """The run of the server that counts, or None when it is not known. The counters of a container start again when it
    is closed and opened, which leaves the start of the instance as it was."""
    container, opened = state.container_id, state.container_open_time
    if not (state.instance_number and state.startup_time and container):
        return None
    if container not in _OPEN_WITH_THE_INSTANCE and not opened:
        return None
    return state.instance_number, state.startup_time, container, state.text(state.context.get("con_name")), opened


class Comparisons:
    """The last counters of each data source and instance: the connections of one pool can reach several instances of a
    cluster in turn, and each counts for itself."""

    def __init__(self) -> None:
        self._sources: dict[str, dict[str | None, _Baseline]] = {}

    def observe(self, name: str, state: State, observed_at: int) -> tuple[list[Change], list[WaitEvent]]:
        """The changes since the last read of this instance, and all wait events of ``state`` with theirs."""
        identity = _identity(state)
        if identity is None or observed_at < state.started_at:
            return [], state.wait_events
        instances = self._sources.setdefault(name, {})
        if state.instance_number not in instances and len(instances) >= MAX_INSTANCES_PER_SOURCE:
            del instances[next(iter(instances))]  # the oldest
        metrics = {
            (metric["scope"], metric["id"]): (int(metric["value"]), metric["unit"])
            for metric in (*state.vital_signs, *state.time_model)
            if metric["id"] in _CUMULATIVE and metric["value"] is not None
        }
        waits: dict[_Key, tuple[int, float | None]] = {
            (wait["scope"], wait["event"]): (int(wait["totalWaits"]), wait["timeWaitedMs"])
            for wait in state.wait_events
            if wait["event"] is not None and wait["totalWaits"] is not None
        }
        baseline = instances.get(state.instance_number)
        if (
            baseline is None
            or identity != baseline.identity
            or observed_at <= baseline.observed_at
            or any(value < baseline.metrics.get(key, (0, 0))[0] for key, (value, _unit) in metrics.items())
            or any(total < baseline.waits.get(key, (0, None))[0] for key, (total, _waited) in waits.items())
        ):
            baseline = instances[state.instance_number] = _Baseline(identity, observed_at)
        changes: list[Change] = [
            {
                "metric": key[1],
                "scope": key[0],
                "unit": unit,
                "delta": str(value - baseline.metrics[key][0]),
                "previousReadAt": baseline.metrics[key][1],
                "readAt": observed_at,
                "qualification": QUALIFICATION,
            }
            for key, (value, unit) in metrics.items()
            if key in baseline.metrics
        ]
        compared = [_compared(wait, baseline) for wait in state.wait_events]
        baseline.metrics.update({key: (value, observed_at) for key, (value, _unit) in metrics.items()})
        baseline.waits.update(waits)
        baseline.observed_at = observed_at
        return changes, compared

    def copy(self) -> Comparisons:
        cloned = Comparisons()
        cloned._sources = {
            name: {
                instance: _Baseline(
                    baseline.identity, baseline.observed_at, dict(baseline.metrics), dict(baseline.waits)
                )
                for instance, baseline in instances.items()
            }
            for name, instances in self._sources.items()
        }
        return cloned

    def retain(self, names: Collection[str]) -> None:
        self._sources = {name: instances for name, instances in self._sources.items() if name in names}


def _compared(wait: WaitEvent, baseline: _Baseline) -> WaitEvent:
    previous = baseline.waits.get((wait["scope"], wait["event"]))
    if previous is None or wait["totalWaits"] is None:
        return wait
    before, now = previous[1], wait["timeWaitedMs"]
    # as decimals: 0.3 - 0.1 is 0.19999999999999998 for floats
    waited = None if before is None or now is None else float(Decimal(str(now)) - Decimal(str(before)))
    return {
        **wait,
        "deltaWaits": str(int(wait["totalWaits"]) - previous[0]),
        "deltaTimeWaitedMs": None if waited is None or waited < 0 else waited,
    }
