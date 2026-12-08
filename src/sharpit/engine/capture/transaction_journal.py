"""Flat ``transaction`` journal event builder (BootUI ``TransactionPayload``, ``TransactionBoundary``)."""

from __future__ import annotations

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
)
# Key lengths + constant "transaction" + 13 non-string scalar fields (ints, bools, Nones);
# the 7 string-or-None fields (traceId, requestId, thread, endThread, method, failureClass, propagation)
# are added per event.
_FIXED_BYTES = sum(map(len, _KEYS)) + len(SOURCE) + 13 * SCALAR_BYTES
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


def build_event(
    *,  # NOSONAR - public keyword-only signature used by out-of-scope callers; grouping would break them
    epoch_millis: int,
    duration_nanos: int,
    trace_id: str | None,
    request_id: str | None,
    thread: str,
    end_thread: str | None = None,
    failed_or_slow: bool,
    method: str,
    rolled_back: bool,
    nested: bool,
    savepoint: bool,
    start_nanos: int,
    error: BaseException | None,
    begun: bool,
    boundary_known: bool,
) -> tuple[dict[str, str | int | bool | None], int, int]:
    """Build a flat scalar ``transaction`` journal event, its charged size, and its loss start."""
    return event_packet(
        epoch_millis,
        duration_nanos,
        trace_id,
        request_id,
        thread,
        end_thread,
        failed_or_slow,
        method,
        rolled_back,
        nested,
        savepoint,
        start_nanos,
        failure_class(error),
        begun,
        boundary_known,
    )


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
) -> tuple[dict[str, str | int | bool | None], int, int]:
    """``build_event`` with the failure class already resolved; the event's keys and values in the same order."""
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
