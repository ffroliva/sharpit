"""Every place where a client can read what the console knows about its settings and a scan."""

from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient

API = "/sharpit/api"
CONFIGURATION = {"config", "mcp get_config", "cli get_config"}
SURFACES = ("get_config", "get_vulnerabilities_report", "vulnerabilities_scan", "get_overview")

EXPOSURES = ["MASKED", "METADATA_ONLY", "FULL", "MASKED, mask_secrets off"]
CheckSurfaces = Callable[[dict[str, str], str, dict[str, str], set[str], str], None]


def read_surfaces(client: TestClient) -> dict[str, str]:
    texts = {"scan": client.post(f"{API}/vulnerabilities/scan").text}
    for path in ("vulnerabilities", "config", "config/overrides", "panels", "overview", "cli"):
        texts[path] = client.get(f"{API}/{path}").text
    for tool in SURFACES:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
        texts[f"mcp {tool}"] = client.post(f"{API}/mcp", json=call).text
        texts[f"cli {tool}"] = client.post(f"{API}/cli/tools/{tool}", json={}).text
    return texts
