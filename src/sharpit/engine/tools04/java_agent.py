from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sharpit.engine.sensors.floor import SensorRefusal, java_agent_report, switch_sensor_for_agents
from sharpit.engine.tools import _ID, _QUERY, CallContext, Tool, ToolCallError  # pyright: ignore[reportPrivateUsage]

_SWITCH = (
    " one supported sharpit agent sensor for this application now; the override is not persisted. id is one of"
    " threads, files, environment, thread-activity, thread-locals, or security-sinks. The agent must be attached and"
    " armed for this application: files and security-sinks are built. security-sinks runs its security checks; its"
    " request-value matching runs only when SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true was set at startup, and"
    " this switch cannot enable it. A supported but unarmed id is refused (409, not armed);"
    " any other id is refused (400). Returns the updated Java Agent report; ask the user before switching."
)


def _status(call: CallContext, _args: dict[str, Any]) -> dict[str, Any]:
    return java_agent_report(call.ctx.capture.sensors)  # no sensors to filter by query in this version


def _switcher(enabled: bool) -> Callable[[CallContext, dict[str, Any]], dict[str, Any]]:
    def switch(call: CallContext, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return switch_sensor_for_agents(args["id"], enabled, call.ctx.capture.sensors)
        except SensorRefusal as refusal:
            raise ToolCallError(refusal.message, refusal.status) from None

    return switch


TOOLS = (
    Tool(
        "get_agent_status",
        "Return the sharpit agent's status: NOT_ATTACHED with a reason in this version, which ships no agent sensors;"
        " versions, the current claim, sensors, and setup. This read never claims, installs, or changes anything."
        " Query with a sensor id to list only matching sensors.",
        _QUERY,
        "java-agent",
        False,
        _status,
    ),
    Tool(
        "enable_agent_sensor",
        "With the user's authorization, switch on" + _SWITCH,
        _ID,
        "java-agent",
        True,
        _switcher(True),
    ),
    Tool(
        "disable_agent_sensor",
        "With the user's authorization, switch off" + _SWITCH,
        _ID,
        "java-agent",
        True,
        _switcher(False),
    ),
)
COMMANDS = {
    "get_agent_status": "agent status",
    "enable_agent_sensor": "agent sensor enable",
    "disable_agent_sensor": "agent sensor disable",
}
