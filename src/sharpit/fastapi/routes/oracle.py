"""``GET {api}/oracle`` (the last read, never connects) and ``POST {api}/oracle/read`` (BootUI ``OracleController``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.routing import BaseRoute, Route

from sharpit.engine.collectors.oracle.service import oracle_report, read_oracle
from sharpit.engine.singleflight import ActionBusy
from sharpit.fastapi.routes import json_response

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

    from sharpit.engine.context import SharpitContext


def build_routes(ctx: SharpitContext, _host_app: object = None) -> list[BaseRoute]:
    api = ctx.settings.api_path[len(ctx.settings.path) :]

    def report(_request: Request) -> Response:
        return json_response(oracle_report(ctx))

    async def read(_request: Request) -> Response:
        try:
            return json_response(await read_oracle(ctx))
        except ActionBusy as exc:
            return json_response(exc.body(), 409)

    return [
        Route(f"{api}/oracle", report, methods=["GET"]),
        Route(f"{api}/oracle/read", read, methods=["POST"]),
    ]
