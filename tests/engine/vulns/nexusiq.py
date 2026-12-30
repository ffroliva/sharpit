"""A loopback Nexus IQ server, its answers, and a scan against it."""

from __future__ import annotations

import json
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from urllib.parse import unquote

import pytest

import sharpit.engine.tools as tools
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.service import VulnerabilityService
from sharpit.engine.context import SharpitContext
from sharpit.settings import load_settings
from vulns.loopback import Server, reply

NAME = "Sonatype Nexus IQ"
FAILED = f"{NAME} scan failed: {NAME}"
PREFIX = "SHARPIT_VULNERABILITIES_NEXUS_IQ_"
APPLICATION = "4537e6fe68c24dd5ac83efd97d4fc2f4"
CVSS3 = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N"
CVSS4 = "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N"


def component(name: str = "lib", version: str = "1.0.0", *issues: object) -> dict[str, Any]:
    return {
        "component": {"packageUrl": f"pkg:pypi/{name}@{version}"},
        "matchState": "exact",
        "securityData": {"securityIssues": list(issues)},
    }


def issue(reference: str = "CVE-2026-0001", **fields: Any) -> dict[str, Any]:
    return {"source": "cve", "reference": reference, "severity": 7.5, "threatCategory": "critical", **fields}


def change(version: str, kind: str = "next-no-violations", name: str = "lib") -> dict[str, Any]:
    return {"type": kind, "data": {"component": {"packageUrl": f"pkg:pypi/{name}@{version}"}}}


def remediation(*changes: object) -> dict[str, Any]:
    return {"remediation": {"versionChanges": list(changes)}}


def detail(identifier: str = "CVE-2026-0001", **fields: Any) -> dict[str, Any]:
    return {"identifier": identifier, "vulnIds": [identifier], **fields}


class NexusIq:
    """Answers the component query with ``components``, or with ``echo`` a clean entry for each requested package, and
    an advisory lookup with the entry of ``details`` that has its identifier (or its place in ``asked``), and the
    remediation of a package URL with its entry of ``remediations``, for ``APPLICATION`` only."""

    def __init__(
        self,
        components: object = (),
        details: Sequence[dict[str, Any]] = (),
        *,
        asked: Sequence[str] = (),
        prefix: str = "",
        echo: bool = False,
        applications: object = None,
        remediations: dict[str, Any] | None = None,
    ) -> None:
        self.applications, self.remediations = applications, remediations or {}
        self.components, self.echo, self.prefix = components, echo, prefix
        self.details = dict(zip(asked or [str(entry["identifier"]) for entry in details], details, strict=True))

    def __call__(self, handler: BaseHTTPRequestHandler, backwards: bool = False) -> None:
        path = handler.path.removeprefix(self.prefix)
        body: Any = None
        if path == "/api/v2/components/details":
            body = {"componentDetails": self.components}
            if self.echo:
                sent = json.loads(handler.sent)["components"]
                listed = [{**component(), "component": entry} for entry in sent]
                body = {"componentDetails": listed[::-1] if backwards else listed}
        elif path.startswith("/api/v2/vulnerabilities/"):
            body = self.details.get(unquote(path.removeprefix("/api/v2/vulnerabilities/")))
        elif path.startswith("/api/v2/applications?"):
            body = None if self.applications is None else {"applications": self.applications}
        elif path.partition("?")[0] == f"/api/v2/components/remediation/application/{APPLICATION}":
            body = self.remediations.get(json.loads(handler.sent)["packageUrl"])
        reply(json.dumps(body).encode(), 404 if body is None else 200)(handler)


class Scan:
    """Scans ``packages`` against ``server`` with a login, unless ``settings`` say otherwise."""

    prefix, provider = PREFIX, "nexus-iq"
    login: ClassVar[dict[str, str]] = {"USERNAME": "iq-reader", "TOKEN": "iq-passcode-1"}

    def __init__(self, state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._state_dir, self._monkeypatch = state_dir, monkeypatch

    def service(
        self, *packages: Package, limits: dict[str, str] | None = None, **settings: str
    ) -> VulnerabilityService:
        self._monkeypatch.setattr(tools, "inventory", lambda: list(packages))
        values = {**self.login, **settings}
        environ = {self.prefix + name: value for name, value in values.items()}
        environ |= {"SHARPIT_VULNERABILITIES_" + name: value for name, value in (limits or {}).items()}
        environ["SHARPIT_VULNERABILITIES_PROVIDER"] = self.provider
        introspector: Any = SimpleNamespace(framework="fastapi", framework_version="0.0")
        context = load_settings({"state_dir": str(self._state_dir)}, environ)
        return tools.vulnerability_service(
            SharpitContext(context, ActivationStatus(True, "ON", "test", ()), introspector)
        )

    def __call__(
        self, server: Server, *packages: Package, limits: dict[str, str] | None = None, **settings: str
    ) -> Any:
        chosen = packages or (Package("lib", "1.0.0", None),)
        return self.service(*chosen, limits=limits, **{"BASE_URI": server.base_uri, **settings}).scan()


def row(report: Any, name: str = "lib") -> Any:
    return next(dep for dep in report["dependencies"] if dep["artifactId"] == name)


def only(report: Any) -> Any:
    """The one finding of ``lib``, or a dict without its keys."""
    found = row(report)["vulnerabilities"]
    return found[0] if len(found) == 1 else {}


def ids(report: Any, name: str = "lib") -> list[str]:
    return [found["id"] for found in row(report, name)["vulnerabilities"]]
