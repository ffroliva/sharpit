"""Counter changes require comparable server boot windows and observations."""

from __future__ import annotations

from sharpit.engine.collectors.mysql.sections import DataSourceData
from sharpit.engine.collectors.mysql.service import MySqlState, _changes

QUALIFICATION = (
    "Status-query observation times, same observed server and no detected restart/counter decrease; "
    "independent resets remain possible."
)


def _sample(
    at: int, uptime: str | None, connections: str, aborted: str | None = None, server_id: str = "server-1"
) -> DataSourceData:
    data = DataSourceData("primary")
    data.server_id = server_id
    data.metrics_started_at = at
    data.metrics_observed_at = at
    data.metrics = []
    if uptime is not None:
        data.metrics.append(
            {"id": "Uptime", "label": "Server uptime", "unit": "seconds", "value": uptime, "scope": "SERVER"}
        )
    data.metrics.append(
        {
            "id": "Connections",
            "label": "Connection attempts",
            "unit": "count",
            "value": connections,
            "scope": "SERVER",
        }
    )
    if aborted is not None:
        data.metrics.append(
            {
                "id": "Aborted_connects",
                "label": "Failed connection attempts",
                "unit": "count",
                "value": aborted,
                "scope": "SERVER",
            }
        )
    return data


def test_changes_require_same_server_uptime_window_and_non_decreasing_counter() -> None:
    # ported: MySqlComparisonTests.exactDeltasUseEachMetricsActualIntervalAcrossPartialReads
    state = MySqlState()
    assert _changes(state, "primary", _sample(100_000, "100", "10", "5")) == []
    assert _changes(state, "primary", _sample(300_000, "150", "20", "7")) == []
    assert _changes(state, "primary", _sample(301_000, "151", "25")) == [
        {
            "metric": "Connections",
            "scope": "SERVER",
            "unit": "count",
            "delta": "5",
            "previousReadAt": 300_000,
            "readAt": 301_000,
            "qualification": QUALIFICATION,
        },
    ]
    assert _changes(state, "primary", _sample(303_000, "153", "30", "9")) == [
        {
            "metric": "Connections",
            "scope": "SERVER",
            "unit": "count",
            "delta": "5",
            "previousReadAt": 301_000,
            "readAt": 303_000,
            "qualification": QUALIFICATION,
        },
        {
            "metric": "Aborted_connects",
            "scope": "SERVER",
            "unit": "count",
            "delta": "2",
            "previousReadAt": 300_000,
            "readAt": 303_000,
            "qualification": QUALIFICATION,
        },
    ]
    assert _changes(state, "primary", _sample(304_000, "154", "1", "10")) == []
    assert _changes(state, "primary", _sample(305_000, "155", "2", server_id="server-2")) == []
    assert _changes(state, "primary", _sample(306_000, "156", "5", server_id="server-2")) == [
        {
            "metric": "Connections",
            "scope": "SERVER",
            "unit": "count",
            "delta": "3",
            "previousReadAt": 305_000,
            "readAt": 306_000,
            "qualification": QUALIFICATION,
        }
    ]
    assert _changes(state, "primary", _sample(307_000, None, "500", "20", "server-2")) == []
