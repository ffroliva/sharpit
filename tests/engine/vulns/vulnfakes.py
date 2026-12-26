"""A fake ``urllib`` opener for the OSV and EPSS clients, which records every request and never opens a socket, and a
fake vulnerability provider."""

import io
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from typing import Any

from sharpit.engine.collectors.vulns.provider import ScannedDependency, ScanOutcome, ScanRequest

FIXTURES = Path(__file__).parents[2] / "fixtures"

Reply = tuple[int, str | bytes | BaseException] | BaseException  # a BaseException body is raised by read()
Handler = Callable[[urllib.request.Request], Reply]


def fixture_text(relative: str) -> str:
    return (FIXTURES / relative).read_text(encoding="utf-8")


class FakeResponse:
    def __init__(self, status: int, body: bytes | BaseException) -> None:
        self.status = status
        self._body = body
        self._stream = io.BytesIO(body) if isinstance(body, bytes) else None

    def read(self, size: int = -1) -> bytes:
        if isinstance(self._body, BaseException):
            raise self._body
        return self._stream.read(size)  # type: ignore[union-attr]

    def read1(self, size: int = -1) -> bytes:
        if isinstance(self._body, BaseException):
            raise self._body
        return self._stream.read1(size)  # type: ignore[union-attr]

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class FakeOpener:
    """Replies via ``handler(request)``: a ``(status, body)`` pair or an exception to raise. 4xx/5xx raise
    ``HTTPError`` as urllib's default opener does."""

    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[urllib.request.Request] = []
        self.timeouts: list[float | None] = []

    def open(self, request: urllib.request.Request, data: Any = None, timeout: float | None = None) -> FakeResponse:
        self.requests.append(request)
        self.timeouts.append(timeout)
        reply = self.handler(request)
        if isinstance(reply, BaseException):
            raise reply
        status, body = reply
        if isinstance(body, BaseException):
            return FakeResponse(status, body)
        raw = body.encode("utf-8") if isinstance(body, str) else body
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "error", Message(), io.BytesIO(raw))
        return FakeResponse(status, raw)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.data) for r in self.requests]  # type: ignore[arg-type]


def replies(*items: Reply) -> FakeOpener:
    """An opener answering successive requests with ``items`` in order."""
    queue = list(items)
    return FakeOpener(lambda _request: queue.pop(0))


class FakeProvider:
    def __init__(
        self,
        *,
        provider_id: str = "acme-sca",
        display_name: str = "Acme SCA",
        enabled: bool = True,
        disabled_message: str = "Acme SCA scanning is disabled.",
        public_network_default: bool = False,
        handler: Callable[[ScanRequest], ScanOutcome] | None = None,
    ) -> None:
        self._id = provider_id
        self._display_name = display_name
        self._enabled = enabled
        self._disabled_message = disabled_message
        self._public_network_default = public_network_default
        self._handler = handler
        self.requests: list[ScanRequest] = []

    @property
    def id(self) -> str:
        return self._id

    @property
    def display_name(self) -> str:
        return self._display_name

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def disabled_message(self) -> str:
        return self._disabled_message

    @property
    def public_network_default(self) -> bool:
        return self._public_network_default

    def scan(self, request: ScanRequest) -> ScanOutcome:
        self.requests.append(request)
        if self._handler is not None:
            return self._handler(request)
        return ScanOutcome.scanned(
            f"Scan completed against {self._display_name}.",
            len(request.candidates),
            [ScannedDependency(pkg, [], query_complete=True, detail_complete=True) for pkg in request.dependencies],
            {},
        )
