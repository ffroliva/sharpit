"""Where a credential of the Dependency-Track settings can be seen: nowhere, except that ``FULL`` and
``mask_secrets`` off show every environment variable of the application in the Configuration panel, these included."""

from __future__ import annotations

import json
import secrets
from typing import Any

import pytest

from vulns.loopback import Serve, reply
from vulns.surfaces import EXPOSURES, CheckSurfaces

UUID = "38640b33-4ba9-4733-bdab-cbfc40c6f8aa"
PREFIX = "SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_"


def _echoing(token: str) -> tuple[bytes, bytes]:
    """The components, and a finding of a server that repeats the key in every text."""
    purl = {"purl": "pkg:pypi/lib@1.0.0"}
    texts = dict.fromkeys(("title", "description", "recommendation"), f"key {token}")
    aliases = [{"cveId": "CVE-2026-0001"}, f"ALIAS-{token}"]
    vulnerability = {**texts, "vulnId": f"INT-{token}", "aliases": aliases, "references": f"https://e.org/?k={token}"}
    return json.dumps([purl]).encode(), json.dumps([{"component": purl, "vulnerability": vulnerability}]).encode()


@pytest.mark.parametrize("exposure", EXPOSURES)
@pytest.mark.parametrize("case", ["refused", "echoed", "in the base URI", "echoed as the upload token"])
def test_no_surface_shows_a_planted_credential(
    case: str, exposure: str, serve: Serve, check_surfaces: CheckSurfaces
) -> None:
    key, user, password = (prefix + secrets.token_hex(20) for prefix in ("odt_", "user", "pw"))
    components, findings = _echoing(key)

    def answer(handler: Any) -> None:
        body = components if "/component/" in handler.path else findings
        if "/component/" not in handler.path and "/finding/" not in handler.path:  # the upload and its token
            body = json.dumps({"token": key, "processing": False}).encode()
        (reply(f"denied {key}".encode(), 401) if case == "refused" else reply(body, 200, X_Total_Count="1"))(handler)

    server = serve(answer)
    base_uri = f"https://{user}:{password}@dt.internal" if case == "in the base URI" else server.base_uri
    environ = {PREFIX + "BASE_URI": base_uri, PREFIX + "API_KEY": key, PREFIX + "PROJECT_UUID": UUID}
    environ["SHARPIT_VULNERABILITIES_PROVIDER"] = "dependency-track"
    environ[PREFIX + "UPLOAD_BOM"] = str(case == "echoed as the upload token")
    statuses = {"refused": "ERROR", "in the base URI": "DISABLED", "echoed as the upload token": "PARTIAL"}
    status = statuses.get(case, "SCANNED")
    environment = {"key", "user", "password"} if case == "in the base URI" else {"key"}
    check_surfaces(environ, exposure, {"key": key, "user": user, "password": password}, environment, status)
