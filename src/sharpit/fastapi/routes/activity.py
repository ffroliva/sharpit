"""``activity`` 2.2.0 routes (lane D2): journal-only feed filters, ``/activity/journal``, ``/activity/resources``."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route

from sharpit.engine.capture import activity, request_journal
from sharpit.engine.paging import parse_int_param
from sharpit.fastapi.http import json_response

_JOURNAL_FILTERS = ("route", "run", "requestId")


def _first_durable_param(values: list[str]) -> str | None:
    return next((value for value in values if request_journal.has_text(value)), None)


def build_routes(ctx: Any, _host_app: Any = None) -> list[BaseRoute]:
    settings = ctx.settings
    api = settings.api_path[len(settings.path) :]

    def activity_feed(request: Request) -> Response:
        params = request.query_params
        no_request = params.get("noRequest")
        journal_filters = any(request_journal.has_text(params.get(name)) for name in _JOURNAL_FILTERS) or (
            (no_request or "").strip().lower() == "true"
        )
        report = activity.activity_report(
            ctx,
            params.get("type"),
            params.get("severity"),
            parse_int_param(params.get("since"), "since"),
            parse_int_param(params.get("limit"), "limit"),
            params.get("q"),
            journal_filters=journal_filters,
            route=params.get("route"),
            run=params.get("run"),
            source=params.get("source"),
            request_id=params.get("requestId"),
            no_request=no_request,
        )
        return json_response(report)

    def journal(_request: Request) -> Response:
        return json_response(activity.journal_status_dto(ctx.capture.journal))

    def resources(_request: Request) -> Response:
        return json_response(activity.resources_dto())

    def request_journal_profile(request: Request) -> Response:
        params = request.query_params
        return json_response(
            request_journal.request_journal_profile(
                ctx,
                request.path_params["id"],
                namespace=_first_durable_param(params.getlist("namespace")),
                application=_first_durable_param(params.getlist("application")),
                run=_first_durable_param(params.getlist("run")),
                instance=_first_durable_param(params.getlist("instance")),
            )
        )

    return [
        Route(f"{api}/activity", activity_feed, methods=["GET"]),
        Route(f"{api}/activity/journal", journal, methods=["GET"]),
        Route(f"{api}/activity/resources", resources, methods=["GET"]),
        Route(f"{api}/activity/request/{{id}}/journal", request_journal_profile, methods=["GET"]),
    ]
