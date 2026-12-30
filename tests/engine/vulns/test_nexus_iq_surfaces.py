"""Where the login of the Nexus IQ settings can be seen: nowhere, except that ``FULL`` and ``mask_secrets`` off show
every environment variable of the application in the Configuration panel, these included."""

from __future__ import annotations

import base64
import secrets
from typing import Any

import pytest

from vulns.loopback import Serve, reply
from vulns.nexusiq import PREFIX, NexusIq, component, detail, issue
from vulns.surfaces import EXPOSURES, CheckSurfaces


def _echoing(shown: str) -> NexusIq:
    """A server that repeats the token and the encoded pair in every text."""
    texts: dict[str, Any] = dict.fromkeys(("description", "explanationMarkdown", "recommendationMarkdown"), shown)
    link = f"https://e.org/?k={shown.replace(' ', '+')}"
    answered = detail(vulnIds=["CVE-2026-0001", f"ALIAS-{shown}"], vulnerabilityLink=link, **texts)
    return NexusIq([component("lib", "1.0.0", issue(url=link))], [answered])


@pytest.mark.parametrize("exposure", EXPOSURES)
@pytest.mark.parametrize("case", ["refused", "echoed", "in the base URI"])
def test_no_surface_shows_a_planted_login(
    case: str, exposure: str, serve: Serve, check_surfaces: CheckSurfaces
) -> None:
    user, token, password = (prefix + secrets.token_hex(20) for prefix in ("user", "iqt", "pw"))
    pair = base64.b64encode(f"{user}:{token}".encode()).decode().rstrip("=")
    shown = f"{token} {pair}"
    server = serve(reply(f"denied {shown}".encode(), 401) if case == "refused" else _echoing(shown))
    base_uri = f"https://x:{password}@iq.internal" if case == "in the base URI" else server.base_uri
    environ = {PREFIX + "BASE_URI": base_uri, PREFIX + "USERNAME": user, PREFIX + "TOKEN": token}
    environ["SHARPIT_VULNERABILITIES_PROVIDER"] = "nexus-iq"
    status = {"refused": "ERROR", "echoed": "SCANNED", "in the base URI": "DISABLED"}[case]
    planted = {"user": user, "token": token, "pair": pair, "password": password}
    environment = {"user", "token", "password"} if case == "in the base URI" else {"user", "token"}
    check_surfaces(environ, exposure, planted, environment, status)
