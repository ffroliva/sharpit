"""The row a transaction recorder keeps: the report's keys, and its own with a leading underscore."""

from __future__ import annotations

import sys
from typing import Any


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


def shown(row: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """The report's ``keys`` of ``row``, those that a recorder leaves to the read added."""
    entry = {
        "propagation": "PARTICIPATING" if row["parentId"] is not None or row["_savepoint"] else "NEW",
        "isolation": "UNKNOWN",  # never queried; BootUI reports UNKNOWN when it cannot tell
        "startTimestamp": row["_startedNs"] // 1_000_000,
        "connectionCount": 1,
        "readOnly": None,
        "errorMessage": None,
    } | row
    return {key: entry[key] for key in keys}


# What every row holds: a recorder's ``begin`` copies it, which is cheaper than a display of more than 15 keys (CPython
# builds those pair by pair), and fills it in place, which saves a call. A dict of up to 21 keys takes 464 bytes and one
# of 22 takes 832, so what the report can derive is left to ``shown``, and two keys are set only when they are needed:
# "errorMessage", and "_handling" of a request that is not sampled (its presence says so).
ROW_TEMPLATE: dict[str, Any] = {
    "id": None,
    "methodName": None,
    "status": "OPEN",
    "endTimestamp": None,
    "durationMillis": 0,
    "parentId": None,
    "thread": None,
    "traceId": None,
    "sqlStatementCount": 0,
    "slow": False,
    "connectionHeld": False,
    "_startedNs": None,
    "_startNanos": None,
    "_connectionId": None,
    "_requestId": None,
    "_otelTraceId": None,
    "_panel": None,
    "_inBuffer": None,
    "_savepoint": None,
    "_journal": None,
    # SQL Trace's cursor and epoch at the begin. An odd epoch is a pause, so the count is unknown; it stays so for a
    # request that is not sampled, which left its statements out of the SQL Trace rows.
    "_sql": (0, 1),
}
