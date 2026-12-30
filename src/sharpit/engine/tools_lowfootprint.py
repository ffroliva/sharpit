"""BootUI-compatible low-footprint status and CLI action tools, and the notice on results whose capture is paused."""

from __future__ import annotations

import gc
from collections.abc import Callable
from typing import Any, cast

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.lowfootprint import LowFootprintService
from sharpit.engine.sqla import SQLA_LISTENERS

RESUME_HINT = (
    "Recording is held by low-footprint mode, not a quiet application. "
    "Call disable_low_footprint (sharpit low-footprint disable) to resume; cleared data is gone. "
    "Native statistics and Java-agent instrumentation may still run."
)
_NOT_PAUSED_HINT = (
    "Low-footprint mode is active, but relevant capture is not known to be paused. Inspect warnings and "
    "get_low_footprint before relying on capture."
)
# McpLowFootprint.TOOL_COMPONENTS: the captures a tool's evidence comes from, by the ids get_low_footprint lists
TOOL_COMPONENTS: dict[str, frozenset[str]] = {
    "get_database_connection_pool_sizing": frozenset({RuntimeJournal.name, SQLA_LISTENERS}),
}
_NONE: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}


def _service(call: Any) -> LowFootprintService:
    return call.ctx.lazy("low-footprint", lambda: LowFootprintService(call.ctx.capture.hooks))


def _status(call: Any, _args: dict[str, Any]) -> dict[str, Any]:
    service = _service(call)
    return low_footprint_status(service, service.status(), call)


def low_footprint_status(
    service: LowFootprintService,
    state: dict[str, object],
    call: Any,
    *,
    gc_requested: bool | None = None,
) -> dict[str, Any]:
    raw_failures = cast(list[str], state["failures"])
    failures: list[str] = []
    for failure in raw_failures:
        name, _, detail = failure.partition(": ")
        failures.append(
            call.ctx.masker.mask_text(f"Could not {'pause' if state['enabled'] else 'resume'} {name}: {detail}")
        )
    hooks = cast(list[str], state["hooks"])
    return {
        "active": cast(bool, state["enabled"]),
        "sinceEpochMillis": service.since_epoch_millis,
        "agentAttached": False,
        "components": [
            {
                "id": name,
                "label": name,
                "suspended": not any(failure.partition(":")[0] == name for failure in raw_failures),
                "failure": next(
                    (
                        call.ctx.masker.mask_text(failure.partition(": ")[2])
                        for failure in raw_failures
                        if failure.startswith(name + ":")
                    ),
                    None,
                ),
            }
            for name in hooks
        ]
        if state["enabled"]
        else [],
        "warnings": failures,
        "offload": None if gc_requested is None else {"gcRequested": gc_requested},
    }


def with_capture_notice(call: Any, tool: str, read: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """``McpLowFootprint.decorate``: the result of a mapped tool, with ``lowFootprint`` while its captures are held.

    The mode is read before and after, so a change during the read marks its evidence too.
    """
    ids = TOOL_COMPONENTS.get(tool)
    if ids is None:
        return read()
    before = _held_components(call, ids)
    payload = read()
    notice = before or _held_components(call, ids)
    return payload if notice is None else {**payload, "lowFootprint": notice}


def _held_components(call: Any, ids: frozenset[str]) -> dict[str, Any] | None:
    status = _status(call, {})
    components = [component for component in status["components"] if component["id"] in ids]
    if not components:  # the mode is off, or none of these captures is installed
        return None
    paused = any(component["suspended"] for component in components)
    return {
        "active": True,
        "paused": paused,
        "sinceEpochMillis": status["sinceEpochMillis"],
        "components": [component["id"] for component in components],
        "warnings": [f"{c['id']}: {c['failure']}" for c in components if c["failure"] is not None],
        "hint": RESUME_HINT if paused else _NOT_PAUSED_HINT,
    }


def _ack(action: str, status: dict[str, Any]) -> dict[str, Any]:
    failed = [component for component in status["components"] if not component["suspended"]]
    return {
        "action": action,
        "active": status["active"],
        "sinceEpochMillis": status["sinceEpochMillis"],
        "agentAttached": status["agentAttached"],
        "warnings": status["warnings"],
        "failedComponents": failed,
        "offload": None,
    }


def _enable(call: Any, _args: dict[str, Any]) -> dict[str, Any]:
    service = _service(call)
    state, changed = service.suspend_with_transition()
    if changed:
        gc.collect()
    return _ack("enabled", low_footprint_status(service, state, call, gc_requested=True))


def _disable(call: Any, _args: dict[str, Any]) -> dict[str, Any]:
    service = _service(call)
    return _ack("disabled", low_footprint_status(service, service.resume(), call, gc_requested=False))


def tool_definitions(tool_type: Any) -> tuple[Any, ...]:
    return (
        tool_type(
            "get_low_footprint",
            "Read low-footprint mode without changing recording: active, sinceEpochMillis, agentAttached, components "
            "with suspension outcomes, and warnings. The Java agent is not paused.",
            _NONE,
            "live-memory",
            False,
            _status,
        ),
        tool_type(
            "enable_low_footprint",
            "Enable low-footprint mode: pause sharpit recording, irreversibly discard buffered diagnostics, and "
            "request GC (which may not reclaim every buffer). Ask for approval first. Idempotent: enabling again does "
            "not clear or request GC again. Returns a compact acknowledgement with offload totals and failures; "
            "get_low_footprint lists component outcomes. The Java agent keeps running.",
            _NONE,
            "live-memory",
            True,
            _enable,
        ),
        tool_type(
            "disable_low_footprint",
            "Disable low-footprint mode and release its recording hold. Cleared data cannot be recovered; individually "
            "paused recorders stay paused. Ask for approval first. Idempotent. Returns a compact acknowledgement with "
            "state and warnings; get_low_footprint lists component outcomes.",
            _NONE,
            "live-memory",
            True,
            _disable,
        ),
    )


COMMANDS = {
    "get_low_footprint": "low-footprint status",
    "enable_low_footprint": "low-footprint enable",
    "disable_low_footprint": "low-footprint disable",
}
