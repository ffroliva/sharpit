"""Where the login of the Nexus IQ settings can be seen: nowhere, except that ``FULL`` and ``mask_secrets`` off show
every environment variable of the application in the Configuration panel, these included."""

from __future__ import annotations

import base64
import json
import logging
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from loopback import Serve, reply, serving
from nexusiq import PREFIX, NexusIq, component, detail, issue
from surfaces import CONFIGURATION, read_surfaces

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import tools
from sharpit.engine.collectors.vulns.inventory import Package


@pytest.fixture
def serve() -> Iterator[Serve]:
    with serving() as start:
        yield start


def _echoing(shown: str) -> NexusIq:
    """A server that repeats the token and the encoded pair in every text."""
    texts: dict[str, Any] = dict.fromkeys(("description", "explanationMarkdown", "recommendationMarkdown"), shown)
    link = f"https://e.org/?k={shown.replace(' ', '+')}"
    answered = detail(vulnIds=["CVE-2026-0001", f"ALIAS-{shown}"], vulnerabilityLink=link, **texts)
    return NexusIq([component("lib", "1.0.0", issue(url=link))], [answered])


@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY", "FULL", "MASKED, mask_secrets off"])
@pytest.mark.parametrize("case", ["refused", "echoed", "in the base URI"])
def test_no_surface_shows_a_planted_login(
    case: str,
    exposure: str,
    serve: Serve,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    user, token, access_token, password = (prefix + secrets.token_hex(20) for prefix in ("user", "iqt", "tok", "pw"))
    pair = base64.b64encode(f"{user}:{token}".encode()).decode().rstrip("=")
    shown = f"{token} {pair}"
    server = serve(reply(f"denied {shown}".encode(), 401) if case == "refused" else _echoing(shown))
    base_uri = f"https://x:{password}@iq.internal" if case == "in the base URI" else server.base_uri
    monkeypatch.setattr(tools, "inventory", lambda: [Package("lib", "1.0.0", None)])
    for name, value in {"BASE_URI": base_uri, "USERNAME": user, "TOKEN": token}.items():
        monkeypatch.setenv(PREFIX + name, value)
    monkeypatch.setenv("SHARPIT_VULNERABILITIES_PROVIDER", "nexus-iq")
    app = FastAPI()
    options: dict[str, Any] = {"enabled": "ON", "state_dir": str(tmp_state_dir), "mcp_enabled": "ON"}
    options |= {"expose_values": exposure.partition(",")[0], "mask_secrets": "off" not in exposure}
    install(app, authentication_token=access_token, **options)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        client.headers["Authorization"] = f"Bearer {access_token}"
        texts = read_surfaces(client)
    status = {"refused": "ERROR", "echoed": "SCANNED", "in the base URI": "DISABLED"}[case]
    assert json.loads(texts["scan"])["scan"]["status"] == status
    assert "SHARPIT_VULNERABILITIES_NEXUS_IQ_USERNAME" in texts["config"]
    captured = capfd.readouterr()
    texts |= {"log": caplog.text, "stdout": captured.out, "stderr": captured.err}
    planted = {"user": user, "token": token, "pair": pair, "access token": access_token, "password": password}
    found = {(where, what) for where, text in texts.items() for what, value in planted.items() if value in text}
    environment = {"user", "token", "password"} if case == "in the base URI" else {"user", "token"}
    unmasked = exposure == "FULL" or "off" in exposure
    assert found == ({(where, what) for where in CONFIGURATION for what in environment} if unmasked else set())
