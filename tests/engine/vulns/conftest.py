"""Fixtures of the vulnerability tests: a loopback server, and what every surface shows of a scan against it."""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import tools
from sharpit.engine.collectors.vulns.inventory import Package
from vulns.loopback import Serve, serving
from vulns.surfaces import CONFIGURATION, CheckSurfaces, read_surfaces


@pytest.fixture
def serve() -> Iterator[Serve]:
    with serving() as start:
        yield start


@pytest.fixture
def check_surfaces(
    tmp_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> CheckSurfaces:
    """Scans ``lib`` with ``environ``. Only an unmasked Configuration panel may show a planted value, and only one of
    ``environment``, the names of the planted values that are in an environment variable."""

    def check(
        environ: dict[str, str], exposure: str, planted: dict[str, str], environment: set[str], status: str
    ) -> None:
        caplog.set_level(logging.DEBUG)
        access_token = f"tok{secrets.token_hex(20)}"
        monkeypatch.setattr(tools, "inventory", lambda: [Package("lib", "1.0.0", None)])
        for name, value in environ.items():
            monkeypatch.setenv(name, value)
        app = FastAPI()
        options: dict[str, Any] = {"enabled": "ON", "state_dir": str(tmp_state_dir), "mcp_enabled": "ON"}
        options |= {"expose_values": exposure.partition(",")[0], "mask_secrets": "off" not in exposure}
        install(app, authentication_token=access_token, **options)
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            client.headers["Authorization"] = f"Bearer {access_token}"
            texts = read_surfaces(client)
        assert json.loads(texts["scan"])["scan"]["status"] == status
        assert [name for name in environ if name not in texts["config"]] == []
        captured = capfd.readouterr()
        texts |= {"log": caplog.text, "stdout": captured.out, "stderr": captured.err}
        values = {**planted, "access token": access_token}
        shown = {(where, what) for where, text in texts.items() for what, value in values.items() if value in text}
        unmasked = exposure == "FULL" or "off" in exposure
        assert shown == ({(where, what) for where in CONFIGURATION for what in environment} if unmasked else set())

    return check
