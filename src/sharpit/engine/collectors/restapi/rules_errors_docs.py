"""REST API errors docs rule checks."""

from __future__ import annotations

from collections.abc import Sequence

from sharpit.engine.collectors.restapi.rules_common import APPLICATION, FRAMEWORK_MODULES, Check, Violation
from sharpit.engine.spi import ApiRouteInfo


def _err001(routes: Sequence[ApiRouteInfo], handlers: Sequence[str]) -> list[Violation]:
    app_handlers = [h for h in handlers if h.partition(":")[0].partition(".")[0] not in FRAMEWORK_MODULES]
    if not routes or app_handlers:
        return []
    return [
        Violation(
            APPLICATION,
            "No application-wide exception handler was registered in app.exception_handlers for"
            f" {len(routes)} route handler(s).",
        )
    ]


CHECKS: dict[str, Check] = {
    "RAPI-ERR-001": _err001,
}
