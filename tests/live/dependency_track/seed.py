"""Seed a throwaway Dependency-Track server and record what it answers to the calls BootUI's provider makes.

    python tests/live/dependency_track/seed.py http://127.0.0.1:8081 --check tests/live/dependency_track/answers

The server is the one of ``compose.yaml``, fresh: the forced first password change works once. ``--out`` saves the
answers as ``<server version>-<name>.json``, with identifiers and times replaced by fixed ones; ``--check`` compares
them with the saved ones and exits 1 when one differs. ``--provider`` lets sharpit's own provider read the large project
and exits 1 when it does not see every package and finding; then it lets the provider upload, reads the component list
back and exits 1 when that is not the uploaded one. Standard library only, except for ``--provider``, which imports
sharpit.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BOOT_SECONDS = 300.0
PROJECT, VERSION = "sample-app", "1.0.0"
KEPT = ("requests", "2.32.3", "pkg:pypi/requests@2.32.3")
NOT_NORMALISED = ("Typing_Extensions", "4.12.2", "pkg:pypi/Typing_Extensions@4.12.2")
DROPPED = ("torch", "2.1.0+cu121", "pkg:pypi/torch@2.1.0%2Bcu121")
MIRRORS = (("vuln-source", "nvd.enabled"), ("vuln-source", "epss.enabled"), ("scanner", "ossindex.enabled"))
# PEP 503 also folds dots and runs of separators, which the package URL rules for PyPI do not mention
SPELLINGS = (
    ("zope.interface", "7.2", "pkg:pypi/zope.interface@7.2"),
    ("Foo__Bar", "1.0", "pkg:pypi/Foo__Bar@1.0"),
    ("torch", "2.1.0+cu121", "pkg:pypi/torch@2.1.0+cu121"),  # the plus sign is not encoded
)
LARGE, AFFECTED = 620, 250  # more than BootUI's pages: 500 components, 200 findings
BACKGROUND = {"metrics", "lastInheritedRiskScore", "lastVulnerabilityAnalysis"}
Component = tuple[str, str, str]


@dataclass(frozen=True)
class Answer:
    request: str
    status: int
    total: str | None
    body: Any


@dataclass(frozen=True)
class Upload:
    token: str
    processing: list[bool]  # what the token endpoint said, poll by poll


@dataclass
class Client:
    base: str
    headers: dict[str, str] = field(default_factory=dict[str, str])

    def call(self, method: str, path: str, body: object = None, *, form: bool = False) -> Answer:
        data, headers = None, dict(self.headers)
        if body is not None:
            encoded = urllib.parse.urlencode(body) if form else json.dumps(body)  # pyright: ignore[reportArgumentType]
            data = encoded.encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        request = urllib.request.Request(self.base + path, data, headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                status, answered, raw = response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            status, answered, raw = error.code, error.headers, error.read()
        text = raw.decode()
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = text  # the login answers with a bare token, an error with a sentence
        return Answer(f"{method} {path}", status, answered.get("X-Total-Count"), parsed)

    def need(self, method: str, path: str, body: object = None, *, form: bool = False) -> Any:
        answer = self.call(method, path, body, form=form)
        if answer.status >= 300:
            raise RuntimeError(f"{answer.request}: {answer.status} {str(answer.body)[:300]}")
        return answer.body


def wait_until_ready(base: str) -> str:
    """The server's version, once it answers."""
    deadline = time.monotonic() + BOOT_SECONDS
    while True:
        try:
            return str(Client(base).need("GET", "/api/version")["version"])
        except (OSError, RuntimeError):
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def sign_in(base: str) -> Client:
    password = secrets.token_urlsafe(24)
    change = {"username": "admin", "password": "admin", "newPassword": password, "confirmPassword": password}
    Client(base).need("POST", "/api/v1/user/forceChangePassword", change, form=True)
    login = {"username": "admin", "password": password}
    token = Client(base).need("POST", "/api/v1/user/login", login, form=True)
    return Client(base, {"Authorization": f"Bearer {token}"})


def team_key(admin: Client, name: str, *permissions: str) -> Client:
    team = admin.need("PUT", "/api/v1/team", {"name": name})["uuid"]
    for permission in permissions:
        admin.need("POST", f"/api/v1/permission/{permission}/team/{team}")
    return Client(admin.base, {"X-Api-Key": admin.need("PUT", f"/api/v1/team/{team}/key")["key"]})


def upload(admin: Client, project: str, components: list[Component]) -> Upload:
    """Upload a BOM and wait until the server says it has processed it."""
    bom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "version": 1,
        "components": [{"type": "library", "name": n, "version": v, "purl": p} for n, v, p in components],
    }
    encoded = base64.b64encode(json.dumps(bom).encode()).decode()
    token = str(admin.need("PUT", "/api/v1/bom", {"project": project, "bom": encoded})["token"])
    polls: list[bool] = []
    while not polls or polls[-1]:
        polls.append(admin.need("GET", f"/api/v1/event/token/{token}")["processing"])
        time.sleep(0.2)
    return Upload(token, polls)


def new_project(admin: Client, name: str, version: str = VERSION) -> str:
    return str(admin.need("PUT", "/api/v1/project", {"name": name, "version": version, "active": True})["uuid"])


def vulnerability(admin: Client, identifier: str) -> str:
    created = {
        "vulnId": identifier,
        "source": "INTERNAL",
        "title": f"Sample finding {identifier}",
        "description": "A sample finding of an internal advisory.",
        "severity": "HIGH",
        "cvssV3Vector": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N",
    }
    return str(admin.need("PUT", "/api/v1/vulnerability", created)["uuid"])


def components_of(client: Client, project: str) -> dict[str, dict[str, Any]]:
    path = f"/api/v1/component/project/{project}?pageNumber=1&pageSize=500"
    return {component["name"]: component for component in client.need("GET", path)}


def sign_in_and_mute(base: str) -> Client:
    """The administrator of a fresh server, with the downloads of vulnerability data switched off."""
    admin = sign_in(base)
    known = {(p["groupName"], p["propertyName"]) for p in admin.need("GET", "/api/v1/configProperty")}
    off = [{"groupName": g, "propertyName": n, "propertyValue": "false"} for g, n in MIRRORS if (g, n) in known]
    admin.need("POST", "/api/v1/configProperty/aggregate", off)
    return admin


def record(admin: Client) -> dict[str, Answer]:
    """Seed the server and return the answers by name."""
    base = admin.base
    reader = team_key(admin, "reader", "VIEW_PORTFOLIO", "VIEW_VULNERABILITY")
    portfolio_only = team_key(admin, "portfolio-only", "VIEW_PORTFOLIO")
    answers: dict[str, Answer] = {}

    project = new_project(admin, PROJECT)
    components, findings = f"/api/v1/component/project/{project}", f"/api/v1/finding/project/{project}"
    everything = "?pageNumber=1&pageSize=500"
    with_suppressed = "?suppressed=true&pageNumber=1&pageSize=200"
    token = upload(admin, project, [KEPT, NOT_NORMALISED, DROPPED]).token
    active, suppressed = vulnerability(admin, "INT-SAMPLE-1"), vulnerability(admin, "INT-SAMPLE-2")
    by_name = components_of(admin, project)
    affected, dropped = by_name[NOT_NORMALISED[0]]["uuid"], by_name[DROPPED[0]]["uuid"]
    admin.need("POST", f"/api/v1/vulnerability/{active}/component/{affected}")
    admin.need("POST", f"/api/v1/vulnerability/{suppressed}/component/{dropped}")
    decision = {"analysisState": "NOT_AFFECTED", "isSuppressed": True}
    admin.need(
        "PUT",
        "/api/v1/analysis",
        {"project": project, "component": dropped, "vulnerability": suppressed, **decision},
    )

    # what the provider reads, with a key that may only read
    lookup = urllib.parse.urlencode({"name": PROJECT, "version": VERSION})
    answers["lookup"] = reader.call("GET", f"/api/v1/project/lookup?{lookup}")
    answers["components"] = reader.call("GET", components + everything)
    answers["findings"] = reader.call("GET", findings + "?suppressed=false&pageNumber=1&pageSize=200")
    answers["findings-suppressed"] = reader.call("GET", findings + with_suppressed)
    for page in (1, 2, 3):
        answers[f"components-page-{page}"] = reader.call("GET", f"{components}?pageNumber={page}&pageSize=2")
        path = f"{findings}?suppressed=true&pageNumber={page}&pageSize=1"
        answers[f"findings-page-{page}"] = reader.call("GET", path)

    spellings = new_project(admin, "spellings")
    upload(admin, spellings, list(SPELLINGS))
    answers["components-spellings"] = reader.call("GET", f"/api/v1/component/project/{spellings}{everything}")

    # refusals
    unknown = uuid.uuid4()
    wrong = Client(base, {"X-Api-Key": "not-a-key"})
    answers["unknown-lookup"] = reader.call("GET", "/api/v1/project/lookup?name=absent&version=1")
    answers["unknown-components"] = reader.call("GET", f"/api/v1/component/project/{unknown}{everything}")
    answers["unknown-findings"] = reader.call("GET", f"/api/v1/finding/project/{unknown}{with_suppressed}")
    answers["no-permission-findings"] = portfolio_only.call("GET", findings + with_suppressed)
    answers["no-permission-upload"] = reader.call("PUT", "/api/v1/bom", {"project": project, "bom": "e30="})
    answers["wrong-key"] = wrong.call("GET", components + everything)
    answers["no-key"] = Client(base).call("GET", components + everything)

    # the token of an upload, on both endpoints
    for name, value in (("token", token), ("unknown-token", str(unknown))):
        answers[f"event-{name}"] = admin.call("GET", f"/api/v1/event/token/{value}")
        answers[f"bom-{name}"] = admin.call("GET", f"/api/v1/bom/token/{value}")
    answers["event-token-reader"] = reader.call("GET", f"/api/v1/event/token/{token}")

    # a second upload without one component, then a third with it again, then an empty one
    upload(admin, project, [KEPT, NOT_NORMALISED])
    answers["components-second-upload"] = reader.call("GET", components + everything)
    answers["findings-second-upload"] = reader.call("GET", findings + with_suppressed)
    upload(admin, project, [KEPT, NOT_NORMALISED, DROPPED])
    answers["components-third-upload"] = reader.call("GET", components + everything)
    answers["findings-third-upload"] = reader.call("GET", findings + with_suppressed)
    upload(admin, project, [])
    answers["components-empty-upload"] = reader.call("GET", components + everything)
    return answers


def large_project(admin: Client) -> list[str]:
    """The page sizes BootUI asks for, on a project larger than one page: counts only, nothing to record."""
    reader = team_key(admin, "large-reader", "VIEW_PORTFOLIO", "VIEW_VULNERABILITY")
    project = new_project(admin, "large")
    done = upload(admin, project, [(f"package-{n}", "1.0", f"pkg:pypi/package-{n}@1.0") for n in range(LARGE)])
    lines = [f"upload of {LARGE} components: processing {done.processing.count(True)} times true, then false"]
    finding = vulnerability(admin, "INT-SAMPLE-LARGE")
    for component in list(components_of(admin, project).values())[:AFFECTED]:
        admin.need("POST", f"/api/v1/vulnerability/{finding}/component/{component['uuid']}")
    for kind, size in (("component", 500), ("finding", 200)):
        seen: set[str] = set()
        for page in (1, 2, 3):
            answer = reader.call("GET", f"/api/v1/{kind}/project/{project}?pageNumber={page}&pageSize={size}")
            names = {item.get("component", item)["name"] for item in answer.body}
            lines.append(
                f"{kind}s page {page} of {size}: {len(answer.body)} received, {len(names - seen)} new,"
                f" X-Total-Count {answer.total}"
            )
            seen |= names
    return lines


def read_with_the_provider(admin: Client) -> str:
    """sharpit's provider on the project of ``large_project``, with a key that may only read."""
    from sharpit.engine.collectors.vulns.dependency_track import create_dependency_track
    from sharpit.engine.collectors.vulns.inventory import Package
    from sharpit.engine.collectors.vulns.provider import ScanRequest
    from sharpit.settings import load_settings

    reader = team_key(admin, "provider", "VIEW_PORTFOLIO", "VIEW_VULNERABILITY")
    values = {
        "base_uri": admin.base,
        "api_key": reader.headers["X-Api-Key"],
        "project_name": "large",
        "project_version": VERSION,
    }
    settings = load_settings({f"vulnerabilities_dependency_track_{name}": value for name, value in values.items()}, {})
    packages = [Package(f"package-{n}", "1.0", None) for n in range(LARGE)]
    request = ScanRequest(packages, packages, max_packages=LARGE, max_advisories=LARGE)
    outcome = create_dependency_track(settings).scan(request)
    affected = sum(bool(dependency.findings) for dependency in outcome.dependencies)
    if (outcome.status, affected) != ("SCANNED", AFFECTED):
        sys.exit(f"provider: {outcome.status}, {affected} affected packages, {outcome.message}")
    return f"{outcome.packages_scanned} packages, {affected} affected, {outcome.message}"


def upload_with_the_provider(admin: Client) -> list[str]:
    """What the server holds after each upload of sharpit's provider, which must be the list it was given."""
    from sharpit.engine.collectors.vulns.component_bom import cyclonedx_bom
    from sharpit.engine.collectors.vulns.dependency_track import create_dependency_track
    from sharpit.engine.collectors.vulns.inventory import Package
    from sharpit.engine.collectors.vulns.provider import ScanRequest
    from sharpit.settings import load_settings

    permissions = ("VIEW_PORTFOLIO", "VIEW_VULNERABILITY", "BOM_UPLOAD")
    creator = team_key(admin, "uploader", *permissions, "PROJECT_CREATION_UPLOAD")

    def scan(client: Client, packages: list[Package], unreadable: int = 0) -> tuple[str, str]:
        values: dict[str, object] = {
            "base_uri": admin.base,
            "api_key": client.headers["X-Api-Key"],
            "project_name": "uploaded",
            "project_version": VERSION,
            "upload_bom": True,
            "auto_create": True,
        }
        settings = load_settings(
            {f"vulnerabilities_dependency_track_{key}": value for key, value in values.items()}, {}
        )
        # one candidate only: the upload must hold the packages beyond the package limit as well
        outcome = create_dependency_track(settings).scan(ScanRequest(packages, packages[:1], unreadable=unreadable))
        return outcome.status, outcome.message

    def held() -> set[tuple[str, str, str]]:
        lookup = urllib.parse.urlencode({"name": "uploaded", "version": VERSION})
        project = admin.need("GET", f"/api/v1/project/lookup?{lookup}")["uuid"]
        return {(c["name"], c["version"], c["purl"]) for c in components_of(admin, project).values()}

    spelled = [(n, v) for n, v, _purl in (KEPT, NOT_NORMALISED, DROPPED, *SPELLINGS[:2])] + [("epoch", "1!2.0")]
    packages = [Package(name, version, None) for name, version in spelled]
    lines = [
        "without PROJECT_CREATION_UPLOAD: " + " ".join(scan(team_key(admin, "no-creator", *permissions), packages))
    ]
    for label, sent, unreadable, expected in (
        ("all packages", packages, 0, packages),
        ("one package fewer", packages[:-1], 0, packages[:-1]),
        ("an unreadable distribution", packages[:1], 1, packages[:-1]),
    ):
        status, message = scan(creator, sent, unreadable)
        wanted = {(c["name"], c["version"], c["purl"]) for c in cyclonedx_bom(expected)["components"]}
        if held() != wanted:
            sys.exit(f"upload of {label}: {status}, {message}\n the server holds {held()}\n and not {wanted}")
        lines.append(f"{label}: the server holds the {len(wanted)} expected components; {status}, {message}")
    return lines


def without_background_values(item: dict[str, Any]) -> dict[str, Any]:
    """A JSON object without what the server computes later, in its own time."""
    return {key: value for key, value in item.items() if key not in BACKGROUND}


def sanitised(answers: dict[str, Answer]) -> dict[str, Answer]:
    """Identifiers numbered in the order they appear and times fixed, so two runs give the same files."""
    seen: dict[str, str] = {}

    def number(match: re.Match[str]) -> str:
        return seen.setdefault(match.group(), f"00000000-0000-4000-8000-{len(seen) + 1:012d}")

    def clean(value: Any) -> Any:
        text = re.sub(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", number, json.dumps(value))
        return json.loads(re.sub(r"\b1[6-9]\d{11}\b", "1700000000000", text), object_hook=without_background_values)

    return {
        name: Answer(clean(answer.request), answer.status, answer.total, clean(answer.body))
        for name, answer in answers.items()
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("base", help="base address of a fresh server, for example http://127.0.0.1:8081")
    parser.add_argument("--out", type=Path, help="folder to save the answers in")
    parser.add_argument("--check", type=Path, help="folder of saved answers to compare with")
    parser.add_argument("--provider", action="store_true", help="also read and upload with sharpit's provider")
    options = parser.parse_args()
    base = options.base.rstrip("/")
    version = wait_until_ready(base)
    print(f"Dependency-Track {version}")
    admin = sign_in_and_mute(base)
    fresh: dict[str, str] = {}
    for name, answer in sanitised(record(admin)).items():
        body: Any = answer.body
        size = f"{len(body)} items" if isinstance(body, list) else str(body)[:160]
        print(f"{name} | {answer.request} -> {answer.status}, X-Total-Count {answer.total}, {size}")
        fresh[f"{version}-{name}.json"] = json.dumps(vars(answer), indent=2) + "\n"
    for line in large_project(admin):
        print(f"large | {line}")
    if options.provider:
        print(f"provider | {read_with_the_provider(admin)}")
        for line in upload_with_the_provider(admin):
            print(f"upload | {line}")
    if options.out:
        options.out.mkdir(parents=True, exist_ok=True)
        for file, content in fresh.items():
            (options.out / file).write_text(content, encoding="utf-8", newline="\n")
    if options.check:
        saved = {path.name: path.read_text(encoding="utf-8") for path in options.check.glob(f"{version}-*.json")}
        different = sorted(file for file in fresh.keys() | saved.keys() if fresh.get(file) != saved.get(file))
        if different or not saved:
            sys.exit(f"{len(saved)} saved answers, different: {', '.join(different)}")
        print(f"the same as the {len(saved)} saved answers")


if __name__ == "__main__":
    main()
