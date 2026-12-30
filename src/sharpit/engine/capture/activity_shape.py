"""The Live Activity row and KPI shape, shared by the buffer feed (``activity``) and the journal feed.

Port of BootUI ``LiveActivityAssembler`` (entry fields, percentile) and ``LiveActivityService.perMinute``. The journal
feed imports this module, never ``activity``, so the two feeds share the shape without an import cycle.
"""

from __future__ import annotations

import math
from typing import Any

ENTRY_KEYS = (
    "id", "type", "timestamp", "severity", "summary", "detail", "durationMs", "correlationId", "method", "path",
    "status", "thread", "profileable", "parentId", "securedPrincipal", "sqlNPlusOneSuspected", "badges",
    "exceptionGroupId",
)  # fmt: skip
ROUTE_KPI_KEYS = ("slowestEndpointRoute", "slowestEndpointRouteId", "slowestEndpointRouteSource")
KPI_KEYS = (
    "requestsPerMinute", "errorRatePercent", "p50LatencyMs", "p95LatencyMs", "slowestEndpoint", "slowestEndpointMs",
    "activeExceptionCount", "sqlPerMinute", "slowestQueryMs", "healthStatus", "heapUsedBytes", "heapMaxBytes",
    "cacheHitRatioPercent", "scheduledTaskFailureCount", "restCallErrorRatePercent", "restCallP95LatencyMs",
    "latencySampleCount", *ROUTE_KPI_KEYS,
)  # fmt: skip


def percentile(sorted_values: list[int], p: int) -> int | None:
    if not sorted_values:
        return None
    index = math.ceil(p / 100 * len(sorted_values)) - 1
    return sorted_values[max(0, min(index, len(sorted_values) - 1))]


def per_minute(stamps_ms: list[int]) -> float:
    """``LiveActivityService.perMinute``: count over the span, a span shorter than a second counts as one second."""
    if len(stamps_ms) < 2:
        return float(len(stamps_ms))
    span = max(stamps_ms) - min(stamps_ms)
    if span <= 0:
        return float(len(stamps_ms))
    return len(stamps_ms) / max(span / 60_000, 1 / 60)


def entry(**fields: Any) -> dict[str, Any]:
    shape: dict[str, Any] = dict.fromkeys(ENTRY_KEYS)
    return {**shape, "profileable": False, "sqlNPlusOneSuspected": False, "badges": [], **fields}


def slowest_route(row: dict[str, Any] | None) -> dict[str, Any]:
    """The route KPIs of the slowest exchange; a row's route is the template or the masked path, never a raw path."""
    if row is None:
        return dict.fromkeys(ROUTE_KPI_KEYS)
    values = (row["route"], f"{row['method']} {row['route']}", row["routeSource"])
    return dict(zip(ROUTE_KPI_KEYS, values, strict=True))


def kpis_from(
    health: str | None,
    exchanges: list[dict[str, Any]],
    sql_stamps_ms: list[int],
    slowest_query_ms: int | None,
    active_exceptions: int,
    slowest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The KPIs of ``exchanges`` (rows with ``durationMs``, ``startNs``, ``status``, ``path``, the route fields), of
    which the slowest is shown unless the caller names another. A named slowest with no exchange leaves the rates
    unmeasured."""
    durations = sorted(r["durationMs"] for r in exchanges)
    unmeasured = slowest is not None and not exchanges
    slowest = slowest or max(exchanges, key=lambda r: r["durationMs"], default=None)
    errors = sum(r["status"] >= 400 for r in exchanges)
    if unmeasured:
        error_rate_percent: float | None = None
    elif exchanges:
        error_rate_percent = round(100 * errors / len(exchanges), 2)
    else:
        error_rate_percent = 0.0
    return {
        "requestsPerMinute": None
        if unmeasured
        else round(per_minute([r["startNs"] // 1_000_000 for r in exchanges]), 2),
        "errorRatePercent": error_rate_percent,
        "p50LatencyMs": percentile(durations, 50),
        "p95LatencyMs": percentile(durations, 95),
        "slowestEndpoint": slowest["path"] if slowest else None,
        "slowestEndpointMs": slowest["durationMs"] if slowest else None,
        "activeExceptionCount": active_exceptions,
        "sqlPerMinute": round(per_minute(sql_stamps_ms), 2),
        "slowestQueryMs": slowest_query_ms,
        "healthStatus": health,
        "heapUsedBytes": None,
        "heapMaxBytes": None,
        "cacheHitRatioPercent": None,
        "scheduledTaskFailureCount": 0,
        "restCallErrorRatePercent": None,
        "restCallP95LatencyMs": None,
        "latencySampleCount": len(durations),
        **slowest_route(slowest),
    }
