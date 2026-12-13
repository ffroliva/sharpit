"""Reset-aware comparisons for MySQL's cumulative status counters."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

Dto = dict[str, Any]

COUNTERS = frozenset(
    {
        "Connections",
        "Aborted_connects",
        "Innodb_buffer_pool_reads",
        "Innodb_buffer_pool_read_requests",
        "Innodb_buffer_pool_wait_free",
        "Innodb_row_lock_waits",
        "Innodb_row_lock_time",
        "Innodb_log_waits",
    }
)
QUALIFICATION = (
    "Status-query observation times, same observed server and no detected restart/counter decrease; "
    "independent resets remain possible."
)


@dataclass(frozen=True)
class CounterSample:
    schema_name: str | None
    started_at: int
    observed_at: int
    metrics: list[Dto]


@dataclass
class CounterBaseline:
    identity: str
    uptime: int
    earliest_boot: int
    latest_boot: int
    metrics: dict[str, tuple[int, int]] = field(default_factory=lambda: {})


def compare_counter_samples(
    previous: CounterBaseline | None, sample: CounterSample, server_id: str | None
) -> tuple[CounterBaseline | None, list[Dto]]:
    if server_id is None or sample.observed_at < sample.started_at:
        return previous, []
    values: dict[str, int | None] = {str(metric.get("id")): _integer(metric.get("value")) for metric in sample.metrics}
    uptime = values.get("Uptime")
    if uptime is None:
        return previous, []

    identity = f"{server_id}\0{sample.schema_name}"
    elapsed = uptime * 1000
    earliest_boot = sample.started_at - elapsed - 999
    latest_boot = sample.observed_at - elapsed
    reset = _reset_detected(previous, identity, uptime, earliest_boot, latest_boot, values)
    baseline = CounterBaseline(identity, uptime, earliest_boot, latest_boot) if reset else previous
    if baseline is None:
        return previous, []
    changes: list[Dto] = []
    for metric in sample.metrics:
        metric_id = str(metric.get("id"))
        current = values.get(metric_id)
        if metric_id not in COUNTERS or current is None:
            continue
        old = baseline.metrics.get(metric_id)
        if old is not None and sample.observed_at > old[1]:
            changes.append(
                {
                    "metric": metric_id,
                    "scope": metric.get("scope"),
                    "unit": metric.get("unit"),
                    "delta": str(current - old[0]),
                    "previousReadAt": old[1],
                    "readAt": sample.observed_at,
                    "qualification": QUALIFICATION,
                }
            )
        baseline.metrics[metric_id] = (current, sample.observed_at)
    baseline.uptime = uptime
    return baseline, changes


def _reset_detected(
    previous: CounterBaseline | None,
    identity: str,
    uptime: int,
    earliest_boot: int,
    latest_boot: int,
    values: dict[str, int | None],
) -> bool:
    if previous is None or identity != previous.identity or uptime < previous.uptime:
        return True
    if earliest_boot > previous.latest_boot + 3000 or latest_boot < previous.earliest_boot - 3000:
        return True
    for metric, current in values.items():
        old = previous.metrics.get(metric)
        if metric in COUNTERS and current is not None and old is not None and current < old[0]:
            return True
    return False


def _integer(value: Any) -> int | None:
    try:
        parsed = int(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None
