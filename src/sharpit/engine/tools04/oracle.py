"""The ``oracle`` panel's MCP/CLI tools (BootUI ``McpToolCatalog`` / ``McpToolDescriptions`` rows, 2.8.0).

``get_oracle_report`` is a read (MCP and CLI); ``oracle_read`` is an action, so it is CLI-only and refused when
the panel or sharpit is read-only.
"""

from __future__ import annotations

from typing import Any

from sharpit.engine.collectors.oracle.service import (
    has_async_engine,
    oracle_report,
    read_oracle,
    summary,
    unavailable_report,
)
from sharpit.engine.tools import CallContext, Tool
from sharpit.engine.tools04._dbread import ASYNC_FROM_CLI as ASYNC_FROM_CLI
from sharpit.engine.tools04._dbread import TOOL_WAIT_TIMEOUT, read_tool

_NONE: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}


def _read(call: CallContext, _args: dict[str, Any]) -> dict[str, Any]:
    return read_tool(
        call,
        product="Oracle",
        timeout=TOOL_WAIT_TIMEOUT,
        refresh=read_oracle,
        summarize=summary,
        has_async=has_async_engine,
        unavailable=unavailable_report,
    )


TOOLS = (
    Tool(
        "oracle_read",
        "Actively read the application's Oracle Database 19c+ SQLAlchemy engines using bounded, read-only, pack-free "
        "queries (never AWR/ASH, SQL Monitor, GV$, V$OPEN_CURSOR, or DBA_FREE_SPACE). Returns vital signs and DB time "
        "composition, sessions/blocking/open cursors, literal-redacted statement rankings with fetch/parse signals, "
        "non-idle wait events, schema tables/stats freshness, indexes, tablespaces/undo, and curated settings/NLS. "
        "This is an operational observation, not an advisor or health score. Inspect each section's scope, reason and "
        "hint: instance and container counters include other clients, and ungranted SYS.V_$* or SYS.DBA_* views "
        "degrade only their section. Unknown values are null; large counters and signatures are exact decimal "
        "strings. It answers with a summary, not the rows: status, message, readAt, truncated, and each datasource's "
        "status, message and sections (id, status, reason, rowCount, truncated). Read the rows, scopes and hints with "
        "get_oracle_report, which returns this read without querying again.",
        _NONE,
        "oracle",
        True,
        _read,
    ),
    Tool(
        "get_oracle_report",
        "Return the last completed Oracle operational report without contacting the database. NOT_READ means no "
        "current evidence, not a healthy database; exposure-policy changes invalidate the cached report. Check readAt, "
        "per-section scope, reason, and limitations before using it. Use oracle_read only when an explicitly approved "
        "fresh observation is needed.",
        _NONE,
        "oracle",
        False,
        lambda call, _args: dict(oracle_report(call.ctx)),
    ),
)
COMMANDS = {"oracle_read": "db oracle read", "get_oracle_report": "db oracle report"}
