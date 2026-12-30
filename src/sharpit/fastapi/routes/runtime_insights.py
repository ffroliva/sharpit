"""``GET {api}/runtime-insights``, ``/insights/{id}`` and ``/resource-profile`` with its four actions (BootUI
``RuntimeInsightsController``). The GETs read what the journal and the last sessions hold. The actions run behind the
guard chain's panel gates (read-only is refused before a handler runs): one starts a Profile resources session, one ends
it, and two pin and clear the baseline that it is compared with. No action takes an argument: a body or a query changes
nothing, and the length of a session is the setting's."""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.routing import BaseRoute, Route

from sharpit.engine.collectors.insights.profile import BaselineRefused, resource_profile
from sharpit.engine.collectors.insights.service import insights_service
from sharpit.fastapi.routes import json_response

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from starlette.requests import Request
    from starlette.responses import Response

    from sharpit.engine.context import SharpitContext


def _baseline(action: Callable[[], dict[str, Any]]) -> Response:
    try:
        return json_response(action())
    except BaselineRefused as refused:
        return json_response({"error": str(refused)}, 409)


def build_routes(ctx: SharpitContext, _host_app: object = None) -> list[BaseRoute]:
    api = ctx.settings.api_path[len(ctx.settings.path) :] + "/runtime-insights"

    def report(_request: Request) -> Response:
        return json_response(insights_service(ctx).report())

    def insight(request: Request) -> Response:
        return json_response(insights_service(ctx).insight(request.path_params["observation_id"]))

    def status(_request: Request) -> Response:
        return json_response(resource_profile(ctx).status())

    def start(_request: Request) -> Response:
        return json_response(resource_profile(ctx).start())

    def stop(_request: Request) -> Response:
        return json_response(resource_profile(ctx).stop())

    def pin(_request: Request) -> Response:
        return _baseline(resource_profile(ctx).pin_baseline)

    def clear(_request: Request) -> Response:
        return _baseline(resource_profile(ctx).clear_baseline)

    return [
        Route(api, report, methods=["GET"]),
        Route(f"{api}/insights/{{observation_id}}", insight, methods=["GET"]),
        Route(f"{api}/resource-profile", status, methods=["GET"]),
        Route(f"{api}/resource-profile", start, methods=["POST"]),
        Route(f"{api}/resource-profile/stop", stop, methods=["POST"]),
        Route(f"{api}/resource-profile/baseline", pin, methods=["POST"]),
        Route(f"{api}/resource-profile/baseline", clear, methods=["DELETE"]),
    ]
