"""The cross-site decision through the FastAPI adapter: header values that cannot be read as an origin are refused.

BootUI's ``java.net.URI`` rejects a port that does not fit an int, so an oversized port is an unreadable origin there.
The Python guard refuses it by its digit count before ``int()``, which raises on a long digit string.
"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.guard import MESSAGE_CROSS_SITE

LOOPBACK = ("127.0.0.1", 5)
API_ACTION = "/sharpit/api/mcp-server/toggle"
OVERSIZED_PORT = "9" * 5000  # more digits than int() converts: 4300 on Python 3.12+


def _client() -> TestClient:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False)
    return TestClient(app, base_url="http://localhost", client=LOOPBACK, raise_server_exceptions=False)


def _outcome(response: Any) -> tuple[int, Any]:
    """Status and body; a body that is not JSON (an unhandled error page) is returned as text, so a failure is an
    assertion on the outcome, not an exception inside the test."""
    is_json = response.headers.get("content-type", "").startswith("application/json")
    return response.status_code, response.json() if is_json else response.text


def test_oversized_origin_port_is_cross_site_without_error() -> None:
    with _client() as client:
        response = client.post(API_ACTION, headers={"Origin": f"http://localhost:{OVERSIZED_PORT}"})

    assert response.status_code == 403
    assert response.json() == {"error": MESSAGE_CROSS_SITE}


def test_oversized_host_port_is_cross_site_without_error() -> None:
    with _client() as client:
        response = client.post(
            API_ACTION, headers={"Host": f"localhost:{OVERSIZED_PORT}", "Origin": "http://localhost"}
        )

    assert response.status_code == 403
    assert response.json() == {"error": MESSAGE_CROSS_SITE}


def test_empty_origin_header_is_refused_by_the_fastapi_adapter() -> None:
    # a present but empty Origin is not an absent one: it names no origin, so it is cross-site on every method
    with _client() as client:
        write = client.post(API_ACTION, headers={"Origin": ""})
        read = client.get("/sharpit/api/overview", headers={"Origin": ""})

    assert write.status_code == 403
    assert write.json() == {"error": MESSAGE_CROSS_SITE}
    assert read.status_code == 403
    assert read.json() == {"error": MESSAGE_CROSS_SITE}
