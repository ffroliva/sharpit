"""JSON responses with the sharpit API header policy."""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from sharpit.engine.headers import security_headers
from sharpit.engine.outgoing import NOTHING, outgoing_json

_LARGE_BODY = 32_768  # above it, reading the texts could hold the event loop of the application for longer than 5 ms
MASKER_KEY = "sharpit.masker"  # set by the guard, which every request passes


class _ApiResponse(JSONResponse):
    keep: AbstractSet[str] = NOTHING

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        answer = bytes(self.body), scope[MASKER_KEY], self.keep
        large = len(self.body) > _LARGE_BODY
        self.body = await run_in_threadpool(outgoing_json, *answer) if large else outgoing_json(*answer)
        self.headers["content-length"] = str(len(self.body))
        await super().__call__(scope, receive, send)


def json_response(data: Any, status: int = 200, keep: AbstractSet[str] = NOTHING) -> Response:
    """``data`` at the root (no envelope), nulls kept, API security and cache headers. ``keep`` names the fields that
    leave as they are (``outgoing``)."""
    response = _ApiResponse(data, status_code=status, headers=dict(security_headers("api")))
    response.keep = keep
    return response


def error(status: int, message: str, **extra: Any) -> Response:
    return json_response({"error": message, **extra}, status)
