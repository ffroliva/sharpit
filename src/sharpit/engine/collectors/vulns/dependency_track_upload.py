"""OWASP Dependency-Track BOM upload and token polling (BootUI ``submitCycloneDxBom`` and ``awaitBomProcessing``).

Uses ``ProviderTransport`` only; never opens a socket or retries a ``PUT /api/v1/bom`` write.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from sharpit.engine.collectors.vulns.component_bom import encode_bom
from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.provider import ScanRequest
from sharpit.engine.collectors.vulns.provider_support import as_object, failure_text, text_field
from sharpit.engine.collectors.vulns.provider_transport import ProviderHttpError, ProviderTransport

DISPLAY_NAME = "OWASP Dependency-Track"
_SETTING = "SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_"
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
INITIAL_POLL_SECONDS = 0.15
MAX_POLL_SECONDS = 0.50
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_POLL_STATUS_CAUSES = {
    401: f"authentication failed; check {_SETTING}API_KEY",
    403: "API key lacks required permissions such as VIEW_PORTFOLIO / VIEW_VULNERABILITY",
    404: "the BOM processing token was not found in Dependency-Track",
    429: "rate limit exceeded",
}


class UploadError(Exception):
    """Fatal upload or workflow error; ``str()`` is a fixed text without credentials or URLs."""


@dataclass(frozen=True)
class UploadTarget:
    """Configured destination of a Dependency-Track BOM upload."""

    host: str
    project_uuid: str | None
    project_name: str
    project_version: str
    auto_create: bool

    @property
    def auto_creates(self) -> bool:
        return self.auto_create and self.project_uuid is None

    def label(self) -> str:
        if self.project_uuid is not None:
            return f"project {self.project_uuid}"
        name = _CONTROL.sub("", self.project_name).strip()
        version = _CONTROL.sub("", self.project_version).strip()
        return f"project '{name}' version '{version}'"

    def effect(self) -> str:
        if self.auto_creates:
            return "creates the project if absent and replaces its component list"
        return "replaces the project's component list"


@dataclass(frozen=True)
class UploadResult:
    """Outcome of the upload-and-poll stage before reading project components and findings."""

    uploaded: bool
    completed: bool
    deadline_expired: bool = False
    reason: str | None = None


def _upload_status_causes(auto_creates: bool) -> dict[int, str]:
    permissions = "BOM_UPLOAD / PROJECT_CREATION_UPLOAD" if auto_creates else "BOM_UPLOAD"
    return {
        401: f"authentication failed; check {_SETTING}API_KEY",
        403: f"API key lacks required permissions such as {permissions}",
        404: "the project was not found in Dependency-Track; check the project settings and the base URI",
        429: "rate limit exceeded",
    }


def _refusal(target: UploadTarget, detail: str) -> UploadResult:
    reason = (
        f"BOM upload to {target.host} ({target.label()}) was refused because {detail} "
        "and uploading replaces the project's component list"
    )
    return UploadResult(uploaded=False, completed=False, reason=reason)


def _prepare_bom(target: UploadTarget, request: ScanRequest) -> str | UploadResult:
    """Encode the whole inventory or return a refusal result without sending any request."""
    if not request.dependencies:
        return _refusal(target, "the dependency inventory is empty")
    if not getattr(request, "inventory_complete", True):
        detail = getattr(request, "inventory_incomplete_reason", None) or "the dependency inventory is incomplete"
        return _refusal(target, detail)
    if not set(request.candidates).issubset(set(request.dependencies)):
        return _refusal(target, "the dependency inventory is cut")
    try:
        return encode_bom(request.dependencies)
    except ValueError:
        return _refusal(target, "the dependency inventory contains an unreadable package")


def _submit_payload(target: UploadTarget, encoded_bom: str) -> dict[str, Any]:
    if target.project_uuid is not None:
        return {"project": target.project_uuid, "bom": encoded_bom}
    payload: dict[str, Any] = {"projectName": target.project_name, "projectVersion": target.project_version}
    if target.auto_creates:
        payload["autoCreate"] = True
    payload["bom"] = encoded_bom
    return payload


def _submit_bom(transport: ProviderTransport, target: UploadTarget, encoded_bom: str) -> str:
    """Send ``PUT /api/v1/bom`` once (never retried) and require a non-empty upload token."""
    what = f"{DISPLAY_NAME} BOM upload"
    try:
        answer = transport.send_json(
            "PUT", "/api/v1/bom", _submit_payload(target, encoded_bom), _MAX_RESPONSE_BYTES, what
        )
    except ProviderHttpError as error:
        raise UploadError(failure_text(error, _upload_status_causes(target.auto_creates))) from None
    token = text_field(as_object(answer), "token")
    if token is None:
        raise UploadError(f"{DISPLAY_NAME} BOM upload did not return an upload token.")
    if _CONTROL.search(token):
        raise UploadError(f"{DISPLAY_NAME} BOM upload returned an invalid upload token.")
    return token


def _poll_state(root: dict[str, Any]) -> Literal["done", "processing", "failed", "unknown"]:
    status = text_field(root, "status")
    upper = status.upper() if status is not None else None
    if upper == "FAILED":
        return "failed"
    processing = root.get("processing")
    if not isinstance(processing, bool):
        return "unknown"
    if upper is not None and upper not in ("PENDING", "IN_PROGRESS", "COMPLETED"):
        return "unknown"
    if processing:
        return "unknown" if upper == "COMPLETED" else "processing"
    return "unknown" if upper in ("PENDING", "IN_PROGRESS") else "done"


def _await_processing(
    transport: ProviderTransport,
    token: str,
    deadline: ScanDeadline,
    sleep: Callable[[float], None],
) -> UploadResult:
    """Poll ``/api/v1/event/token/{token}`` with 404 fallback to ``/api/v1/bom/token/{token}``."""
    encoded = quote(token, safe="")
    use_legacy = False
    delay = INITIAL_POLL_SECONDS
    what = f"{DISPLAY_NAME} BOM processing poll"
    while not deadline.check_expired():
        prefix = "/api/v1/bom/token/" if use_legacy else "/api/v1/event/token/"
        try:
            answer = transport.get_json(prefix + encoded, None, _MAX_RESPONSE_BYTES, what)
        except ProviderHttpError as error:
            if error.status == 404 and not use_legacy:
                use_legacy = True
                continue
            if error.kind == "deadline" or deadline.check_expired():
                return UploadResult(
                    uploaded=True,
                    completed=False,
                    deadline_expired=True,
                    reason="the scan deadline was reached while waiting for BOM analysis",
                )
            raise UploadError(failure_text(error, _POLL_STATUS_CAUSES)) from None
        state = _poll_state(as_object(answer))
        if state == "failed":
            raise UploadError(f"{DISPLAY_NAME} BOM analysis workflow reported status FAILED.")
        if state == "done":
            return UploadResult(uploaded=True, completed=True)
        if state == "unknown":
            return UploadResult(uploaded=True, completed=False, reason="BOM analysis returned an unknown state")
        remaining = deadline.remaining()
        if remaining <= 0:
            deadline.mark_expired()
            break
        sleep(min(delay, remaining))
        delay = min(MAX_POLL_SECONDS, delay * 2)
    return UploadResult(
        uploaded=True,
        completed=False,
        deadline_expired=True,
        reason="the scan deadline was reached while waiting for BOM analysis",
    )


def upload_bom(
    transport: ProviderTransport,
    target: UploadTarget,
    request: ScanRequest,
    deadline: ScanDeadline,
    sleep: Callable[[float], None] = time.sleep,
) -> UploadResult:
    """Upload the full inventory BOM once and poll completion, or refuse without sending a request."""
    prepared = _prepare_bom(target, request)
    if isinstance(prepared, UploadResult):
        return prepared
    token = _submit_bom(transport, target, prepared)
    return _await_processing(transport, token, deadline, sleep)
