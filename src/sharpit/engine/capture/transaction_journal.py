"""Flat ``transaction`` journal event builder (BootUI ``TransactionPayload``, ``TransactionBoundary``)."""

from __future__ import annotations

from typing import Any

from sharpit.engine.capture.journal import SCALAR_BYTES

SOURCE = "transaction"

_KEYS = (
    "source",
    "epochMillis",
    "durationNanos",
    "traceId",
    "requestId",
    "thread",
    "endThread",
    "dataSource",
    "failedOrSlow",
    "method",
    "rolledBack",
    "nested",
    "savepoint",
    "startNanos",
    "readOnly",
    "isolation",
    "rollbackOnly",
    "failureClass",
    "begun",
    "boundaryKnown",
    "propagation",
    "ormSession",
)
# Key lengths + constant "transaction" + 14 non-string scalar fields (ints, bools, Nones);
# the 7 string-or-None fields (traceId, requestId, thread, endThread, method, failureClass, propagation)
# are added per event.
_FIXED_BYTES = sum(map(len, _KEYS)) + len(SOURCE) + 14 * SCALAR_BYTES
# Every key in event order, the constant fields set. Copying it and storing the rest is cheaper than a display of
# more than 15 keys, which CPython builds pair by pair.
_TEMPLATE: dict[str, str | int | bool | None] = dict.fromkeys(_KEYS) | {
    "source": SOURCE,
    "readOnly": False,
    "rollbackOnly": False,
}


def failure_class(error: BaseException | None) -> str | None:
    """Qualified exception class name for ``error``, or ``None``; never holds raw error text."""
    if error is None:
        return None
    cls = type(error)
    return cls.__qualname__ if cls.__module__ in ("builtins", "") else f"{cls.__module__}.{cls.__qualname__}"


def event_packet(
    epoch_millis: int,  # NOSONAR - positional one-frame hot-path builder; grouping allocates per transaction
    duration_nanos: int,
    trace_id: str | None,
    request_id: str | None,
    thread: str,
    end_thread: str | None,
    failed_or_slow: bool,
    method: str,
    rolled_back: bool,
    nested: bool,
    savepoint: bool,
    start_nanos: int,
    fail_cls: str | None,
    begun: bool,
    boundary_known: bool,
    orm_session: bool | None = None,
) -> tuple[dict[str, str | int | bool | None], int, int]:
    """A flat scalar ``transaction`` journal event, its charged size and its loss start; ``fail_cls`` is
    ``failure_class(error)``. ``orm_session`` (no BootUI counterpart): whether an ORM session used the connection at the
    commit or rollback; None when that was not observed. Callers off the hot path pass every field by keyword."""
    # BootUI TransactionBoundary.observed(known, nested, savepoint).journalPropagation()
    if not (begun and boundary_known):
        propagation = "UNKNOWN"
    elif savepoint:
        propagation = "NESTED"
    elif nested:
        propagation = "REQUIRES_NEW"
    else:
        propagation = "REQUIRED"
    event = _TEMPLATE.copy()
    event["epochMillis"] = epoch_millis
    event["durationNanos"] = duration_nanos
    event["traceId"] = trace_id
    event["requestId"] = request_id
    event["thread"] = thread
    event["endThread"] = end_thread
    event["failedOrSlow"] = failed_or_slow
    event["method"] = method
    event["rolledBack"] = rolled_back
    event["nested"] = nested
    event["savepoint"] = savepoint
    event["startNanos"] = start_nanos
    event["failureClass"] = fail_cls
    event["begun"] = begun
    event["boundaryKnown"] = boundary_known
    event["propagation"] = propagation
    event["ormSession"] = orm_session
    size = (
        _FIXED_BYTES
        + (SCALAR_BYTES if trace_id is None else len(trace_id))
        + (SCALAR_BYTES if request_id is None else len(request_id))
        + len(thread)
        + (SCALAR_BYTES if end_thread is None else len(end_thread))
        + len(method)
        + (SCALAR_BYTES if fail_cls is None else len(fail_cls))
        + len(propagation)
    )
    started = epoch_millis if request_id is not None or trace_id is not None else 0
    return event, size, started


def incomplete_packet(row: dict[str, Any]) -> tuple[dict[str, str | int | bool | None], int, int]:
    """The event of a recorder's row that has not ended: no duration, and an unknown boundary."""
    return event_packet(
        epoch_millis=int(row["_startedNs"]) // 1_000_000,
        duration_nanos=-1,
        trace_id=row["_otelTraceId"],
        request_id=row["_requestId"],
        thread=str(row["thread"]),
        end_thread=None,
        failed_or_slow=False,
        method=str(row["methodName"]),
        rolled_back=False,
        nested=row["parentId"] is not None,
        savepoint=bool(row["_savepoint"]),
        start_nanos=int(row["_startNanos"]),
        fail_cls=None,
        begun=True,
        boundary_known=False,
    )
