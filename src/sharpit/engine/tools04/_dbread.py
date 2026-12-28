"""Shared CLI/MCP action helper for database runtime read tools."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from typing import Any

from sharpit.engine.context import SharpitContext
from sharpit.engine.dbread import READ_BUDGET, STATEMENT_TIMEOUT
from sharpit.engine.tools import CallContext
from sharpit.engine.tools04.hostloop import running_host_loop, wait_on_host_loop

ASYNC_FROM_CLI = (
    "Reads of async engines run from the panel only: the CLI cannot reach the application's event loop, and an "
    "async engine's pool must not be driven from a second loop."
)
TOOL_WAIT_TIMEOUT = READ_BUDGET + 2 * STATEMENT_TIMEOUT + 5


def read_tool[Report: Mapping[str, Any]](
    call: CallContext,
    *,
    product: str,
    timeout: float,
    refresh: Callable[[SharpitContext], Coroutine[Any, Any, Report]],
    summarize: Callable[[Report], dict[str, Any]],
    has_async: Callable[[SharpitContext], bool],
    unavailable: Callable[[str], Report],
) -> dict[str, Any]:
    """Tool handlers run on a worker thread: the read goes to the app's loop when it is running, else a fresh one."""
    ctx = call.ctx
    loop = running_host_loop(call.host_loop_provider)
    if loop is not None:
        return summarize(
            wait_on_host_loop(
                loop,
                refresh(ctx),
                timeout,
                f"{product} read timed out.",
                f"{product} read is unavailable: the application's event loop is not running.",
            )
        )
    if has_async(ctx):
        return summarize(unavailable(ASYNC_FROM_CLI))
    return summarize(asyncio.run(refresh(ctx)))
