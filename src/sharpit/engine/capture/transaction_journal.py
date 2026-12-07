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


def failure_class(error: BaseException | None) -> str | None:
    """Qualified exception class name for ``error``, or ``None``; never holds raw error text."""
    if error is None:
        return None
    cls = type(error)
    return cls.__qualname__ if cls.__module__ in ("builtins", "") else f"{cls.__module__}.{cls.__qualname__}"


def propagation_for(*, begun: bool, boundary_known: bool, nested: bool, savepoint: bool) -> str:
    """BootUI ``TransactionBoundary.observed(known, nested, savepoint).journalPropagation()``."""
    if not (begun and boundary_known):
        return "UNKNOWN"
    if savepoint:
        return "NESTED"
    if nested:
        return "REQUIRES_NEW"
    return "REQUIRED"


def _str_bytes(value: str | None) -> int:
    return SCALAR_BYTES if value is None else len(value)


def build_event(
    *,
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
    fail_cls = failure_class(error)
    propagation = propagation_for(begun=begun, boundary_known=boundary_known, nested=nested, savepoint=savepoint)
    event: dict[str, str | int | bool | None] = {
        "source": SOURCE,
        "epochMillis": epoch_millis,
        "durationNanos": duration_nanos,
        "traceId": trace_id,
        "requestId": request_id,
        "thread": thread,
        "endThread": end_thread,
        "dataSource": None,
        "failedOrSlow": failed_or_slow,
        "method": method,
        "rolledBack": rolled_back,
        "nested": nested,
        "savepoint": savepoint,
        "startNanos": start_nanos,
        "readOnly": False,
        "isolation": None,
        "rollbackOnly": False,
        "failureClass": fail_cls,
        "begun": begun,
        "boundaryKnown": boundary_known,
        "propagation": propagation,
    }
    size = (
        _FIXED_BYTES
        + _str_bytes(trace_id)
        + _str_bytes(request_id)
        + len(thread)
        + _str_bytes(end_thread)
        + len(method)
        + _str_bytes(fail_cls)
        + len(propagation)
    )
    started = epoch_millis if request_id is not None or trace_id is not None else 0
    return event, size, started
