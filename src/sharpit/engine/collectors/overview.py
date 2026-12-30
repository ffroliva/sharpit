"""``GET {api}/overview`` (port of BootUI ``OverviewDto``; spec 8 Overview)."""

from __future__ import annotations

import platform
import sys
from collections.abc import Mapping
from typing import Any

from sharpit import __version__
from sharpit.engine.advisors.scan import AdvisorScan
from sharpit.engine.context import SharpitContext
from sharpit.engine.masking import Masker
from sharpit.engine.panels import disabled_reason
from sharpit.engine.spi import SECURITY_ADVISOR_DISABLED_MESSAGE, AppInfo


def _vendor() -> str:
    gil_enabled = getattr(sys, "_is_gil_enabled", lambda: True)()
    return platform.python_implementation() + ("" if gil_enabled else " (free-threaded)")


_STATIC_ONLY_REASON = (
    f"{SECURITY_ADVISOR_DISABLED_MESSAGE} A Security scan checks local static analyzer declarations only."
)


def _security_advisor_status(ctx: SharpitContext, info: AppInfo) -> tuple[str, str | None]:
    panel = ctx.settings.panels.get("security")
    if panel is not None and not panel.enabled:
        return "DISABLED", disabled_reason("security")
    if info.framework == "FastAPI":
        return "AVAILABLE", None
    # The static-only outcome depends on project files, which this GET never reads: report the cached scan.
    service = ctx.peek("security")
    scan = service.last_scan() if isinstance(service, AdvisorScan) else None
    if scan is None:
        return "NOT_SCANNED", _STATIC_ONLY_REASON
    return scan["status"], scan["message"]


def _link(masker: Masker, url: str | None) -> str | None:
    """``url`` as declared, or None when masking hides a part of it: a link with a masked part leads nowhere."""
    if url is None:
        return None
    text = masker.mask_text(url)
    if text is None:  # METADATA_ONLY withholds every text: whether this one holds a secret is read by its twin
        text = masker.masked_twin().mask_text(url)
    return url if text == url == masker.mask_request_path(url) else None


def overview_dto(ctx: SharpitContext, scope: Mapping[str, Any]) -> dict[str, Any]:
    info = ctx.introspector.app_info()
    security_status, security_reason = _security_advisor_status(ctx, info)
    server = scope.get("server")
    # app_root_path is the host's root_path; inside the mount root_path already ends with the sharpit path
    root = scope.get("app_root_path", scope.get("root_path"))
    python_version = platform.python_version()
    python_implementation = _vendor()
    return {
        "bootUiVersion": __version__,
        "sharpitVersion": __version__,
        "applicationName": info.title or "application",
        "frameworkName": info.framework,
        "frameworkVersion": info.framework_version,
        "javaVersion": python_version,
        "pythonVersion": python_version,
        "javaVendor": python_implementation,
        "pythonImplementation": python_implementation,
        "activeProfiles": list(ctx.profiles),
        "defaultProfiles": [],
        "webApplicationType": "ASGI",
        "serverPort": server[1] if server else None,
        "managementPort": None,
        "contextPath": ctx.masker.mask_request_path(root) if root else None,
        "startupTimeMillis": ctx.startup_time_ms,
        "activation": ctx.activation.to_dto(),
        "openApiUrl": _link(ctx.masker, info.docs_url),
        "securityAdvisorStatus": security_status,
        "securityAdvisorReason": security_reason,
        "run": {
            "instanceId": ctx.instance_id,
            "runId": ctx.run_id,
            "ordinal": ctx.run_ordinal,
            "startedAt": ctx.started_at_ms,
        },
    }
