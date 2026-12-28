"""OWASP Dependency-Track BOM upload and token polling (BootUI ``submitCycloneDxBom`` and ``awaitBomProcessing``).

Uses ``ProviderTransport`` only; never opens a socket or retries a ``PUT /api/v1/bom`` write.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from sharpit.engine.collectors.vulns.component_bom import encode_bom
from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.provider import ScanRequest
from sharpit.engine.collectors.vulns.provider_support import as_object, failure_text, text_field
from sharpit.engine.collectors.vulns.provider_transport import Kind, ProviderHttpError, ProviderTransport, cleaner
from sharpit.engine.masking import Exposure, Masker

DISPLAY_NAME = "OWASP Dependency-Track"
_SETTING = "SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_"
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
INITIAL_POLL_SECONDS = 0.15
MAX_POLL_SECONDS = 0.50
_MASKER = Masker(Exposure.MASKED, True)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_NOT_SENT: tuple[Kind, ...] = ("address", "cleartext", "connect", "tls")
_REPLACES = "; an upload replaces the project's component list."
# 4.13.6 answers processing=false for a token it does not know, too, so the end of the analysis cannot be seen
PROCESSED = (
    " The server accepted the list and reports it as processed; sharpit cannot confirm that its analysis has ended, "
    "so findings may be missing."
)
UNCONFIRMED = (
    "The package list was uploaded to Dependency-Track, and sharpit cannot confirm that the analysis on the server has "
    "ended: findings may be missing."
)
_POLL_STATUS_CAUSES = {
    401: f"authentication failed; check {_SETTING}API_KEY",
    403: "API key lacks required permissions such as VIEW_PORTFOLIO / VIEW_VULNERABILITY / BOM_UPLOAD",
    404: "the BOM processing token was not found in Dependency-Track",
    429: "rate limit exceeded",
}


class UploadError(Exception):
    """Fatal upload or workflow error; ``str()`` names the target when it may have received the package list."""


def shown_setting(setting: str, credentials: Iterable[str]) -> str:
    """A project setting as a text may name it: without control characters and without a credential typed into it."""
    # masks under FULL too: a credential typed into a project setting is not a name to show
    return _MASKER.mask_text(cleaner(credentials)(_CONTROL.sub("", setting).strip())) or ""


@dataclass(frozen=True)
class UploadTarget:
    """Configured destination of a Dependency-Track BOM upload."""

    label: str  # the server and the project, as every text about an upload names them
    project_uuid: str | None
    project_name: str
    project_version: str
    auto_create: bool

    @property
    def auto_creates(self) -> bool:
        return self.auto_create and self.project_uuid is None

    def announcement(self) -> str:
        """What a scan will do, for whoever is about to start it."""
        created = " A project that does not exist is created." if self.auto_creates else ""
        return (
            f"A scan uploads the names and versions of all installed packages to {self.label}, "
            f"which replaces the project's component list.{created}"
        )

    def sent(self, verb: str = "were uploaded to", effect: str = _REPLACES) -> str:
        return f" The names and versions of all installed packages {verb} {self.label}{effect}"


@dataclass(frozen=True)
class UploadResult:
    """Outcome of the upload-and-poll stage before reading project components and findings."""

    uploaded: bool
    completed: bool
    deadline_expired: bool = False
    reason: str | None = None


def _upload_status_causes(target: UploadTarget) -> dict[int, str]:
    permissions = "BOM_UPLOAD / PROJECT_CREATION_UPLOAD" if target.auto_creates else "BOM_UPLOAD"
    hint = "check the project settings and the base URI"
    if target.project_uuid is None and not target.auto_create:
        hint = f"create it first or set {_SETTING}AUTO_CREATE=true"
    # 4.13.6 answers 401 when the key may upload but not create the project
    refused = ", or the API key lacks PROJECT_CREATION_UPLOAD" if target.auto_creates else ""
    return {
        401: f"authentication failed{refused}; check {_SETTING}API_KEY",
        403: f"API key lacks required permissions such as {permissions}",
        404: f"the project was not found in Dependency-Track; {hint}",
        429: "rate limit exceeded",
    }


def _refusal(target: UploadTarget, detail: str) -> UploadResult:
    reason = (
        f"the upload to {target.label} was refused, because {detail} "
        "and an upload replaces the project's component list"
    )
    return UploadResult(uploaded=False, completed=False, reason=reason)


def _prepare_bom(target: UploadTarget, request: ScanRequest) -> str | UploadResult:
    """Encode the whole inventory or return a refusal result without sending any request."""
    if not request.dependencies:
        return _refusal(target, "the dependency inventory is empty")
    if request.unreadable:
        return _refusal(target, "the dependency inventory is incomplete")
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
        if error.kind in _NOT_SENT:
            note = ""
        elif error.kind == "redirect" or (error.kind == "status" and (error.status or 0) < 500):
            note = target.sent("were sent to", ", which did not accept them.")
        else:  # the server may have processed the list
            note = target.sent("may have reached")
        raise UploadError(failure_text(error, _upload_status_causes(target)) + note) from None
    token = text_field(as_object(answer), "token")
    if token is None:
        raise UploadError(f"{DISPLAY_NAME} BOM upload did not return an upload token.{target.sent()}")
    if _CONTROL.search(token):
        raise UploadError(f"{DISPLAY_NAME} BOM upload returned an invalid upload token.{target.sent()}")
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


_PollStep = Literal["done", "processing", "failed", "unknown", "retry_legacy", "expired"]


def _fetch_poll_state(
    transport: ProviderTransport,
    target: UploadTarget,
    encoded: str,
    use_legacy: bool,
    deadline: ScanDeadline,
) -> tuple[_PollStep, bool]:
    prefix = "/api/v1/bom/token/" if use_legacy else "/api/v1/event/token/"
    what = f"{DISPLAY_NAME} BOM processing poll"
    try:
        answer = transport.get_json(prefix + encoded, None, _MAX_RESPONSE_BYTES, what)
    except ProviderHttpError as error:
        if error.status == 404 and not use_legacy:
            return "retry_legacy", True
        if error.kind == "deadline" or deadline.check_expired():
            return "expired", use_legacy
        raise UploadError(failure_text(error, _POLL_STATUS_CAUSES) + target.sent()) from None
    return _poll_state(as_object(answer)), use_legacy


def _terminal_poll_result(state: _PollStep, target: UploadTarget) -> UploadResult | None:
    if state == "failed":
        raise UploadError(f"{DISPLAY_NAME} BOM analysis workflow reported status FAILED.{target.sent()}")
    if state == "done":
        return UploadResult(uploaded=True, completed=True)
    if state == "unknown":
        return UploadResult(uploaded=True, completed=False, reason="BOM analysis returned an unknown state")
    return None


def _await_processing(
    transport: ProviderTransport,
    target: UploadTarget,
    token: str,
    deadline: ScanDeadline,
    sleep: Callable[[float], None],
) -> UploadResult:
    """Poll ``/api/v1/event/token/{token}`` with 404 fallback to ``/api/v1/bom/token/{token}``."""
    encoded = quote(token, safe="")
    use_legacy = False
    delay = INITIAL_POLL_SECONDS
    while not deadline.check_expired():
        state, use_legacy = _fetch_poll_state(transport, target, encoded, use_legacy, deadline)
        if state == "retry_legacy":
            continue
        if state == "expired":
            break
        if (finished := _terminal_poll_result(state, target)) is not None:
            return finished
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
    return _await_processing(transport, target, token, deadline, sleep)
