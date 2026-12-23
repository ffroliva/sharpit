"""Transport for provider requests that carry a credential (placeholder: none of its rules hold yet)."""

from __future__ import annotations

import json
import ssl as ssl
import urllib.request
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.provider import DEFAULT_REQUEST_TIMEOUT

CREDENTIALED_BASE_URI_RULE = ""


class ProviderHttpError(Exception):
    def __init__(self, status: int | None, kind: str, message: str) -> None:
        super().__init__(status, kind, message)
        self.status = status
        self.kind = kind


def parse_credentialed_base_uri(text: str | None) -> str | None:
    return ""


class ProviderTransport:
    def __init__(
        self,
        base_uri: str,
        headers: Mapping[str, str],
        deadline: ScanDeadline,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        self._base_uri = base_uri
        self._headers = dict(headers)

    def get_json(
        self, path: str, query: Mapping[str, str | int] | None, max_bytes: int, what: str, *, expect: type = dict
    ) -> Any:
        return self._send("GET", path + ("?" + urlencode(query) if query else ""), None)

    def send_json(self, method: str, path: str, body: object, max_bytes: int, what: str, *, expect: type = dict) -> Any:
        return self._send(method, path, json.dumps(body).encode())

    def _send(self, method: str, path: str, data: bytes | None) -> Any:
        request = urllib.request.Request(self._base_uri + path, data, self._headers, method=method)
        with urllib.request.build_opener().open(request, timeout=5) as response:
            response.read()
        return None
