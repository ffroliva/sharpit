"""``GET {api}/github`` (local state only) and the REST-only ``POST {api}/github/refresh`` action.

The guard refuses the POST when the panel is disabled or read-only before this handler runs. The handler is sync, so
Starlette runs the bounded network refresh in its threadpool. BootUI has no single-flight on this action.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.routing import BaseRoute, Route

from sharpit.engine.collectors.github.selection import (
    GitHubSelectionError,
    parse_refresh_selection,
    parse_remote_selection,
)
from sharpit.engine.tools04.github import github_dashboard
from sharpit.fastapi.routes import error, json_response

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

    from sharpit.engine.context import SharpitContext


def _query_multimap(request: Request) -> dict[str, list[str]]:
    query: dict[str, list[str]] = {}
    for key, value in request.query_params.multi_items():
        query.setdefault(key, []).append(value)
    return query


def build_routes(ctx: SharpitContext, _host_app: object = None) -> list[BaseRoute]:
    api = ctx.settings.api_path[len(ctx.settings.path) :]

    def report(request: Request) -> Response:
        try:
            remote = parse_remote_selection(_query_multimap(request))
        except GitHubSelectionError as exc:
            return error(400, str(exc))
        return json_response(github_dashboard(ctx).dashboard(remote))

    def refresh(request: Request) -> Response:
        try:
            selection = parse_refresh_selection(_query_multimap(request))
        except GitHubSelectionError as exc:
            return error(400, str(exc))
        return json_response(github_dashboard(ctx).refresh(selection.remote, selection.host, selection.repository))

    return [
        Route(f"{api}/github", report, methods=["GET"]),
        Route(f"{api}/github/refresh", refresh, methods=["POST"]),
    ]
