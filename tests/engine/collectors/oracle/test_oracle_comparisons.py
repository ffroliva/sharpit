"""What changed between two Oracle reads: only between counters of one instance and one start of its container."""

from __future__ import annotations

from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import state

from sharpit.engine.collectors.oracle.common import State, metric
from sharpit.engine.collectors.oracle.comparisons import MAX_INSTANCES_PER_SOURCE, Comparisons

LOCK = "enq: TX - row lock contention"


def _wait(event: str, total: str | None, waited: float | None) -> Any:
    return {
        "waitClass": "Application",
        "event": event,
        "scope": "CONTAINER",
        "totalWaits": total,
        "totalTimeouts": "0",
        "timeWaitedMs": waited,
        "averageWaitMs": None,
        "deltaWaits": None,
        "deltaTimeWaitedMs": None,
    }


def _sample(
    *,
    reads: str | None = "1000",
    waits: Any = (("5", 250.0),),
    context: dict[str, Any] | None = None,
    started_at: int = 0,
    **identity: Any,
) -> State:
    current = state(context={"con_id": "3", "con_name": "FREEPDB1", **(context or {})}, started_at=started_at)
    known = {
        "instance_number": "1",
        "startup_time": "2026-12-10T07:00:00",
        "container_open_time": "2026-12-10T08:00:00",
        **identity,
    }
    for name, value in known.items():
        setattr(current, name, value)
    current.vital_signs = [
        metric("session logical reads", "session logical reads", reads, "blocks", "CONTAINER", "SYS.V_$CON_SYSSTAT"),
        metric("sessions_current", "Sessions (current)", reads, "count", "INSTANCE", "SYS.V_$RESOURCE_LIMIT"),
    ]
    current.time_model = [metric("DB time", "DB time", "600000", "us", "CONTAINER", "SYS.V_$CON_SYS_TIME_MODEL")]
    current.wait_events = [_wait(f"{LOCK} {n}" if n else LOCK, *wait) for n, wait in enumerate(waits)]
    return current


def _changes(comparisons: Comparisons, sample: State, observed_at: int) -> dict[str | None, str | None]:
    return {change["metric"]: change["delta"] for change in comparisons.observe("orders", sample, observed_at)[0]}


def _deltas(comparisons: Comparisons, sample: State, observed_at: int) -> tuple[str | None, float | None]:
    wait = comparisons.observe("orders", sample, observed_at)[1][0]
    return wait["deltaWaits"], wait["deltaTimeWaitedMs"]


def test_a_cumulative_counter_changes_and_a_gauge_does_not() -> None:
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(), 10_000)
    changes, _waits = comparisons.observe("orders", _sample(reads="1500"), 20_000)
    assert changes[:1] == [
        {
            "metric": "session logical reads",
            "scope": "CONTAINER",
            "unit": "blocks",
            "delta": "500",
            "previousReadAt": 10_000,
            "readAt": 20_000,
            "qualification": "Same instance, startup time, and container open time with non-decreasing counters.",
        }
    ]
    assert [change["metric"] for change in changes] == ["session logical reads", "DB time"]


def test_a_wait_changes_by_its_count_and_its_exact_time() -> None:
    comparisons = Comparisons()
    first = _deltas(comparisons, _sample(waits=[("5", 0.1)]), 10_000)
    second = _deltas(comparisons, _sample(waits=[("9", 0.3)]), 20_000)
    assert first == (None, None)
    assert second == ("4", 0.2)  # 0.3 - 0.1 as floats is 0.19999999999999998


def test_waits_without_a_readable_event_are_not_compared_with_each_other() -> None:
    comparisons, seen = Comparisons(), []
    for observed_at, totals in ((10_000, ("5", "100")), (20_000, ("6", "101"))):
        sample = _sample(waits=[(total, 250.0) for total in totals])
        sample.wait_events = [{**wait, "event": None} for wait in sample.wait_events]
        seen = comparisons.observe("orders", sample, observed_at)[1]
    assert [(wait["deltaWaits"], wait["deltaTimeWaitedMs"]) for wait in seen] == [(None, None)] * 2


def test_a_change_counts_from_the_last_read_that_saw_the_counter() -> None:
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(), 10_000)
    unread, _waits = comparisons.observe("orders", _sample(reads=None), 20_000)
    changes, _waits = comparisons.observe("orders", _sample(reads="1500"), 30_000)
    assert [change["metric"] for change in unread] == ["DB time"]
    assert (changes[0]["delta"], changes[0]["previousReadAt"]) == ("500", 10_000)


@pytest.mark.parametrize(
    ("before", "after"),
    [((None, 250.0), ("9", 450.0)), (("5", 250.0), (None, 450.0))],
    ids=["unknown before", "unknown now"],
)
def test_an_unknown_number_of_waits_has_no_change(before: Any, after: Any) -> None:
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(waits=[before]), 10_000)
    changes = _changes(comparisons, _sample(reads="1500", waits=[after]), 20_000)
    deltas = _deltas(comparisons, _sample(reads="1500", waits=[after]), 30_000)
    assert changes == {"session logical reads": "500", "DB time": "0"}
    assert deltas == ((None, None) if after[0] is None else ("0", 0.0))


@pytest.mark.parametrize(
    ("before", "after"), [(None, 450.0), (250.0, None), (450.0, 250.0)], ids=["unknown before", "unknown now", "less"]
)
def test_a_time_that_is_unknown_or_went_back_has_no_change(before: float | None, after: float | None) -> None:
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(waits=[("5", before)]), 10_000)
    assert _deltas(comparisons, _sample(waits=[("9", after)]), 20_000) == ("4", None)


@pytest.mark.parametrize(
    "restarted",
    [
        {"startup_time": "2026-12-11T07:00:00"},
        {"container_open_time": "2026-12-10T12:30:00"},
        {"context": {"con_id": "4"}},
        {"context": {"con_name": "OTHERPDB"}},
        {"reads": "999"},
        {"waits": [("4", 250.0)]},
    ],
    ids=["instance", "container", "container id", "container name", "counter", "wait"],
)
def test_a_reset_starts_a_new_baseline(restarted: dict[str, Any]) -> None:
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(), 10_000)
    changes, waits = comparisons.observe("orders", _sample(**restarted), 20_000)
    after = _changes(comparisons, _sample(**{**restarted, "reads": "1600"}), 30_000)
    assert changes == []
    assert waits[0]["deltaWaits"] is None
    assert after["session logical reads"] == str(1600 - int(restarted.get("reads", "1000")))


@pytest.mark.parametrize("observed_at", [10_000, 9_000], ids=["the same moment", "a clock that went back"])
def test_a_read_that_is_not_later_starts_a_new_baseline(observed_at: int) -> None:
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(), 10_000)
    assert _changes(comparisons, _sample(reads="1500"), observed_at) == {}
    assert _changes(comparisons, _sample(reads="1600"), 20_000) == {"session logical reads": "100", "DB time": "0"}


def test_a_read_that_ends_before_it_starts_is_not_compared() -> None:
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(), 10_000)
    assert _changes(comparisons, _sample(reads="1500", started_at=20_001), 20_000) == {}
    assert _changes(comparisons, _sample(reads="1600"), 30_000)["session logical reads"] == "600"


@pytest.mark.parametrize(
    "unknown",
    [
        {"instance_number": None},
        {"startup_time": None},
        {"container_open_time": None},
        {"context": {"con_id": None}},
    ],
    ids=["instance", "startup", "container opening", "container"],
)
def test_a_server_that_is_not_fully_known_is_not_compared(unknown: dict[str, Any]) -> None:
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(**unknown), 10_000)
    changes, waits = comparisons.observe("orders", _sample(reads="1500", **unknown), 20_000)
    assert changes == []
    assert [wait["totalWaits"] for wait in waits] == ["5"]


@pytest.mark.parametrize("container", ["0", "1"], ids=["no containers", "root"])
def test_a_container_that_opens_with_its_instance_needs_no_time_of_its_own(container: str) -> None:
    own: dict[str, Any] = {"context": {"con_id": container}, "container_open_time": None}
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(**own), 10_000)
    assert _changes(comparisons, _sample(reads="1500", **own), 20_000)["session logical reads"] == "500"


def test_each_instance_of_a_cluster_has_its_own_baseline() -> None:
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(), 10_000)
    other = _changes(comparisons, _sample(reads="7000", instance_number="2"), 20_000)
    assert other == {}
    assert _changes(comparisons, _sample(reads="1500"), 30_000)["session logical reads"] == "500"
    assert _changes(comparisons, _sample(reads="7001", instance_number="2"), 40_000)["session logical reads"] == "1"


def test_a_source_keeps_the_baselines_of_eight_instances() -> None:
    comparisons = Comparisons()
    for number in range(1, 10):
        comparisons.observe("orders", _sample(instance_number=str(number)), number * 1_000)
    kept = _changes(comparisons, _sample(reads="1500", instance_number="2"), 20_000)
    oldest = _changes(comparisons, _sample(reads="1500", instance_number="1"), 21_000)
    assert MAX_INSTANCES_PER_SOURCE == 8
    assert kept["session logical reads"] == "500"
    assert oldest == {}


def test_a_source_that_is_gone_loses_its_baseline_and_another_keeps_it() -> None:
    comparisons = Comparisons()
    for name in ("orders", "billing"):
        comparisons.observe(name, _sample(), 10_000)
    comparisons.retain({"billing"})
    gone = comparisons.observe("orders", _sample(reads="1500"), 20_000)[0]
    kept = comparisons.observe("billing", _sample(reads="1500"), 20_000)[0]
    assert gone == []
    assert kept[0]["delta"] == "500"


def test_a_comparison_leaves_the_rows_of_the_read_unchanged() -> None:
    comparisons = Comparisons()
    comparisons.observe("orders", _sample(), 10_000)
    sample = _sample(waits=[("9", 450.0)])
    waits = comparisons.observe("orders", sample, 20_000)[1]
    assert waits[0]["deltaWaits"] == "4"
    assert sample.wait_events[0]["deltaWaits"] is None
