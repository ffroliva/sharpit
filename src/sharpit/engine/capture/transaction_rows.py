"""The row a transaction recorder keeps: the report's keys, and its own with a leading underscore."""

from __future__ import annotations

import sys
from typing import Any


def build_row(
    entry_id: int,
    key: int,
    parent: int | None,
    method: str,
    thread: str,
    trace_id: str | None,
    connection_id: str | None,
    request_id: str | None,
    otel_trace_id: str | None,
    now: int,
    start_ns: int,
) -> dict[str, Any]:
    row = _ROW_TEMPLATE.copy()
    row["id"] = entry_id
    row["methodName"] = method or "unknown"
    row["propagation"] = "PARTICIPATING" if parent is not None else "NEW"
    row["startTimestamp"] = now // 1_000_000
    row["parentId"] = parent
    row["thread"] = thread
    row["traceId"] = trace_id
    row["_startedNs"] = now
    row["_startNanos"] = start_ns
    row["_connectionId"] = connection_id
    row["_key"] = key
    row["_requestId"] = request_id
    row["_otelTraceId"] = otel_trace_id
    return row


def failed(row: dict[str, Any], status: str) -> bool:
    """Whether the row of a request that is not sampled ends without a known outcome, or is rolled back by an exception
    that was not being handled when it began. SQLAlchemy also rolls back what is closed without a commit, as every
    session that only read, so a rollback alone is no failure.

    shortcut: the exception is known by its address, to hold no frame of the application, and an async engine rolls back
    in a greenlet that sees none; the outcome of the request decides then. Upgrade when SQLAlchemy hands it to the
    event.
    """
    raised = sys.exception()
    return status == "UNKNOWN" or (status == "ROLLED_BACK" and raised is not None and id(raised) != row["_handling"])


# Every row key in order, the constant fields set: ``build_row`` copies it, which is cheaper than a display of more
# than 15 keys (CPython builds those pair by pair).
_ROW_TEMPLATE: dict[str, Any] = {
    "id": None,
    "methodName": None,
    "propagation": None,
    "isolation": "UNKNOWN",  # never queried; BootUI reports UNKNOWN when it cannot tell
    "status": "OPEN",
    "startTimestamp": None,
    "endTimestamp": None,
    "durationMillis": 0,
    "parentId": None,
    "thread": None,
    "traceId": None,
    "sqlStatementCount": 0,
    "connectionCount": 1,
    "readOnly": None,
    "slow": False,
    "connectionHeld": False,
    "errorMessage": None,
    "_startedNs": None,
    "_startNanos": None,
    "_connectionId": None,
    "_key": None,
    "_requestId": None,
    "_otelTraceId": None,
    "_panel": None,
    "_inBuffer": None,
    "_savepoint": None,
    "_journal": None,
    "_sqlStart": None,
    "_sqlEpoch": None,
    "_sampled": True,
    "_handling": None,
}

INTERNAL_KEYS = (
    "_startedNs",
    "_startNanos",
    "_connectionId",
    "_key",
    "_requestId",
    "_otelTraceId",
    "_panel",
    "_inBuffer",
    "_savepoint",
    "_journal",
    "_sqlStart",
    "_sqlEpoch",
    "_sampled",
    "_handling",
)
