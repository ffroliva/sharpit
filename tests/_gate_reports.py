"""The two answers the runtime gate reads, built by the functions that answer them.

``rows``, ``sensors`` and ``coverage`` entries are written out here; ``shape`` compares their keys with those of a
running application (``tests/fastapi/test_runtime_gate_planted.py``).
"""

from __future__ import annotations

from typing import Any

from sharpit.engine.collectors.insights import agent_view
from sharpit.engine.collectors.sideeffects import agent_report
from sharpit.engine.sensors.floor import SIDE_EFFECT_SENSORS
from sharpit.engine.testsession.runtime_gate import SINK_KIND

SITE = "app.repo:OwnerRepository.find"
_LINKED = {"byRequestId": 3, "byExecutionId": 0, "byTraceId": 0, "unlinked": 0}
HTTP = {"source": "http", "events": 3, **_LINKED, "dropped": 0}
SQL = {**HTTP, "source": "sql"}
REFUSED = "anonymous-data-reach"
_NO_FACT = (
    "insideMethod", "origin", "location", "lastExitStatus", "client", "capture", "capturedBy", "parameter",
)  # fmt: skip
_ZERO = ("failed", "completed", "nonZeroExits", "totalMillis", "maxMillis", "leftRunning")


def row(kind: Any = "SQL text", count: Any = 1, site: str | None = SITE) -> dict[str, Any]:
    return {
        "scope": "route",
        "attribution": "GET /private-route",
        "sensor": "security-sinks",
        "kind": kind,
        "target": "private target",
        "callSite": site,
        "count": count,
        **dict.fromkeys(_NO_FACT),
        **dict.fromkeys(_ZERO, 0),
        "firstSeen": 1,
        "lastSeen": 1,
        "exemplarRequestIds": ["private"],
        "requests": 1,
        "detail": "private detail",
    }


def request_values(unconfirmed: int = 0, sql_not_recorded: tuple[str, ...] = (), **counters: int) -> dict[str, Any]:
    """The request-value keys of the answer, from the holder's ``counters``; those left out are zero."""
    names = (*agent_report._SKIPPED, *agent_report._MORE_GAPS, "values", "checks", "sqlChecks", "valuesTooShort")
    holder = {**dict.fromkeys(names, 0), **counters}
    return agent_report.request_values(holder, True, unconfirmed, (), False, list(sql_not_recorded))


def sinks(
    *rows: dict[str, Any],
    held: int = 6,
    checked: int = 1,
    sql_checked: int | None = None,
    skipped: int = 0,
    dropped: int = 0,
    unconfirmed: int = 0,
    omitted: int = 0,
    off: tuple[str, ...] = (),
    sql_not_recorded: tuple[str, ...] = (),
    **changes: Any,
) -> dict[str, Any]:
    """The answer of ``get_side_effects`` for ``security-sinks``, of a complete session unless a parameter says so."""
    sensors = [
        {
            "id": name,
            "group": group,
            "label": label,
            "state": "disabled" if name in off else "recording",
            "reason": None,
            "rows": 0,
            "occurrences": 0,
            "dropped": dropped if name == "security-sinks" else 0,
            "hooks": [],
            "toggle": None,
        }
        for name, group, label in SIDE_EFFECT_SENSORS
    ]
    values = request_values(
        unconfirmed,
        sql_not_recorded,
        values=held,
        checks=checked,
        sqlChecks=checked if sql_checked is None else sql_checked,
        pairsSkipped=skipped,
    )
    matched = len(rows) + omitted
    report = agent_report.agent_dto(True, None, "security-sinks", sensors, rows, matched, ["private"], values)
    return {**report, **changes}


def view(requests: int = 3, complete: Any = True, **changes: Any) -> dict[str, Any]:
    """The answer of ``get_runtime_insights``."""
    window = agent_view._WindowCoverage(
        requests=requests,
        coverage=[dict(HTTP), dict(SQL)] if requests else [],
        not_run=[f"{REFUSED}: NOT_APPLICABLE, sharpit observes no authorization decision"],
        not_exercised=[],
        not_exercised_omitted=0,
        evaluated_checks=["safe-method-dml"] if requests else [],
        complete_window=complete,
        exercised_owner_counts={},
    )
    none = agent_view._ObservationSlice(observations=[], omitted=0, insufficient=0, partial=0)
    return {**agent_view._list(True, None, SINK_KIND, window, none, ["private"], []), **changes}


def shape(effects: dict[str, Any], insights: dict[str, Any]) -> dict[str, frozenset[str]]:
    """The keys of the two answers and of what they nest, which the entries of one list share."""
    nested = {
        "rows": effects["rows"],
        "sensors": effects["sensors"],
        "coverage": insights["coverage"],
        "requestValueGaps": [effects["requestValueGaps"]],
        "effects": [effects],
        "insights": [insights],
    }
    found: dict[str, frozenset[str]] = {}
    for name, entries in nested.items():
        assert entries, name
        (found[name],) = {frozenset(entry) for entry in entries}
    return found
