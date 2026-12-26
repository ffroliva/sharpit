"""Where a credential of the Dependency-Track settings can be seen: nowhere, except that ``FULL`` and
``mask_secrets`` off show every environment variable of the application in the Configuration panel, these included."""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from loopback import Serve, reply, serving

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import tools
from sharpit.engine.collectors.vulns.inventory import Package

API = "/sharpit/api"
UUID = "38640b33-4ba9-4733-bdab-cbfc40c6f8aa"
PREFIX = "SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_"
CONFIGURATION = {"config", "mcp get_config", "cli get_config"}
SURFACES = ("get_config", "get_vulnerabilities_report", "vulnerabilities_scan", "get_overview")


@pytest.fixture
def serve() -> Iterator[Serve]:
    with serving() as start:
        yield start


def _surfaces(client: TestClient) -> dict[str, str]:
    texts = {"scan": client.post(f"{API}/vulnerabilities/scan").text}
    for path in ("vulnerabilities", "config", "config/overrides", "panels", "overview"):
        texts[path] = client.get(f"{API}/{path}").text
    for tool in SURFACES:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
        texts[f"mcp {tool}"] = client.post(f"{API}/mcp", json=call).text
        texts[f"cli {tool}"] = client.post(f"{API}/cli/tools/{tool}", json={}).text
    return texts


def _echoing(token: str) -> tuple[bytes, bytes]:
    """The components, and a finding of a server that repeats the key in every text."""
    purl = {"purl": "pkg:pypi/lib@1.0.0"}
    texts = dict.fromkeys(("title", "description", "recommendation"), f"key {token}")
    aliases = [{"cveId": "CVE-2026-0001"}, f"ALIAS-{token}"]
    vulnerability = {**texts, "vulnId": f"INT-{token}", "aliases": aliases, "references": f"https://e.org/?k={token}"}
    return json.dumps([purl]).encode(), json.dumps([{"component": purl, "vulnerability": vulnerability}]).encode()


@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY", "FULL", "MASKED, mask_secrets off"])
@pytest.mark.parametrize("case", ["refused", "echoed", "in the base URI"])
def test_no_surface_shows_a_planted_credential(
    case: str,
    exposure: str,
    serve: Serve,
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    key, access_token, user, password = (prefix + secrets.token_hex(20) for prefix in ("odt_", "tok", "user", "pw"))
    components, findings = _echoing(key)

    def answer(handler: Any) -> None:
        body = components if "/component/" in handler.path else findings
        (reply(f"denied {key}".encode(), 401) if case == "refused" else reply(body, 200, X_Total_Count="1"))(handler)

    server = serve(answer)
    base_uri = f"https://{user}:{password}@dt.internal" if case == "in the base URI" else server.base_uri
    monkeypatch.setattr(tools, "inventory", lambda: [Package("lib", "1.0.0", None)])
    for name, value in {"BASE_URI": base_uri, "API_KEY": key, "PROJECT_UUID": UUID}.items():
        monkeypatch.setenv(PREFIX + name, value)
    monkeypatch.setenv("SHARPIT_VULNERABILITIES_PROVIDER", "dependency-track")
    app = FastAPI()
    options: dict[str, Any] = {"enabled": "ON", "state_dir": str(tmp_state_dir), "mcp_enabled": "ON"}
    options |= {"expose_values": exposure.partition(",")[0], "mask_secrets": "off" not in exposure}
    install(app, authentication_token=access_token, **options)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        client.headers["Authorization"] = f"Bearer {access_token}"
        texts = _surfaces(client)
    status = {"refused": "ERROR", "echoed": "SCANNED", "in the base URI": "DISABLED"}[case]
    assert json.loads(texts["scan"])["scan"]["status"] == status
    assert "SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_API_KEY" in texts["config"]
    captured = capfd.readouterr()
    texts |= {"log": caplog.text, "stdout": captured.out, "stderr": captured.err}
    planted = {"key": key, "token": access_token, "user": user, "password": password}
    shown = {(where, what) for where, text in texts.items() for what, value in planted.items() if value in text}
    environment = {"key", "user", "password"} if case == "in the base URI" else {"key"}
    unmasked = exposure == "FULL" or "off" in exposure
    assert shown == ({(where, what) for where in CONFIGURATION for what in environment} if unmasked else set())
