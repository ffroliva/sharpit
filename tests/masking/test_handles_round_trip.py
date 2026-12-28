"""A value the console lists and a caller sends back is a handle: it works as it was listed.

The listings of a handle leave it as the rules show it (``outgoing.HANDLES``). Each case reads that listing, sends the
listed value back and reads what the action or the lookup did. Every other text of the same answer still ends with
``masking.more``.
"""

from __future__ import annotations

import functools
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import pytest

sa = pytest.importorskip("sqlalchemy")
orm = pytest.importorskip("sqlalchemy.orm")
prometheus = pytest.importorskip("prometheus_client")
pydantic_settings = pytest.importorskip("pydantic_settings")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import panels, sqla, tools  # noqa: E402
from sharpit.engine.collectors.cache.clear import InProcessCacheProvider  # noqa: E402
from sharpit.engine.collectors.vulns.interpreter import Finding  # noqa: E402
from sharpit.engine.collectors.vulns.provider import ScannedDependency, ScanOutcome, ScanRequest  # noqa: E402
from sharpit.engine.masking import MASK  # noqa: E402
from sharpit.engine.outgoing import HANDLES  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

SECRET = "a1B2" * 6
KEY = "gh" + "p_" + SECRET
GLUED = f"pool_{KEY}_0"
HIDDEN = f"pool_{MASK}"
AWS = "AK" + "IA" + "Q7" * 8
SETTING = f"APP_{AWS}"
CONFIG_FIELD = "app_sharpit_handle_probe"
CONFIG_SETTING = CONFIG_FIELD.upper()
TAG_KEY = f"queue_{KEY}"
EVENT_TYPE = f"LOGIN_{KEY}"
PACKAGE = "acme-" + "glpat" + "-exporter-for-gitlab"
API = "/sharpit/api"
RULE = "DB-HIB-002"
IDENTITY = f"ds=db|table={GLUED}"


class _StubVulnerabilityProvider:
    id = "stub"
    display_name = "Stub"
    enabled = True
    disabled_message = ""
    public_network_default = False

    def scan(self, request: ScanRequest) -> ScanOutcome:
        finding = Finding("CVE-2026-12345", "summary", None, "HIGH", 7.5, "3.1", [], [], [], False)
        deps = [ScannedDependency(p, [finding] if p.name == PACKAGE else [], True, True) for p in request.dependencies]
        return ScanOutcome.scanned("Scanned.", len(deps), deps)


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    real = panels.panel_is_implemented
    monkeypatch.setattr(panels, "panel_is_implemented", lambda panel: panel == "cache" or real(panel))
    monkeypatch.setenv(SETTING, "on")
    monkeypatch.delenv(CONFIG_SETTING, raising=False)
    app_settings = type(
        f"App_{KEY}",
        (pydantic_settings.BaseSettings,),
        {"__annotations__": {CONFIG_FIELD: str}, CONFIG_FIELD: "on"},
    )()
    dist = tmp_path / "site" / "acme-1.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {PACKAGE}\nVersion: 1.0\n", "utf-8")
    monkeypatch.setattr(sys, "path", [*sys.path, str(dist.parent)])

    base: Any = orm.declarative_base()
    mapped = type(f"Row_{KEY}", (base,), {"__tablename__": "row", "id": sa.Column(sa.Integer, primary_key=True)})
    ini = tmp_path / f"alembic-{GLUED}.ini"
    ini.write_text("[alembic]\nscript_location = m\n", "utf-8")
    counter = prometheus.Counter(f"jobs_{KEY}", "help", [TAG_KEY])
    counter.labels(GLUED).inc()
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, mcp_enabled="ON", models=base,
                     settings=[app_settings], state_dir=str(tmp_path / "state"), alembic_config=str(ini),
                     vulnerabilities_vex_file=str(tmp_path / "vex.cdx.json"), cache_clear_enabled=True)  # fmt: skip
    context = cast(Any, handle.context)
    tools.vulnerability_service(context)._provider = _StubVulnerabilityProvider()
    engine = sa.create_engine(f"sqlite:///{(tmp_path / GLUED).as_posix()}", poolclass=sa.pool.QueuePool)
    context.capture.engine_registry.add(engine)
    context.capture.security_logs.add(EVENT_TYPE, f"svc-{GLUED}", {"note": GLUED}, None)
    context.cache_provider = InProcessCacheProvider()
    context.cache_provider.register(f"m-{GLUED}", f"c-{GLUED}", functools.lru_cache(lambda: 1))

    @app.get(f"/files/{GLUED}/{{number}}")
    def files(number: str) -> str:  # pyright: ignore[reportUnusedFunction]
        return number

    try:
        with TestClient(
            app, base_url="http://localhost", client=("127.0.0.1", 50000), headers={"origin": "http://localhost"}
        ) as found:
            found.get(f"/files/{GLUED}/7")
            found.post(f"{API}/alembic/refresh")
            yield found
            assert mapped  # the registry holds a class weakly
    finally:
        prometheus.REGISTRY.unregister(counter)
        handle.uninstall_capture()
        sqla.detach_all()
        engine.dispose()


def _get(client: TestClient, path: str, /, **params: Any) -> Any:
    return client.get(API + path, params=params).json()


def _cli(client: TestClient, tool: str) -> Any:
    return client.post(f"{API}/cli/tools/{tool}", json={}).json()


def _mcp(client: TestClient, tool: str) -> Any:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
    return client.post(f"{API}/mcp", json=call).json()["result"]["structuredContent"]


def _dismiss(client: TestClient) -> None:
    assert client.post(f"{API}/dismissed-findings", json={"ruleId": RULE, "identity": IDENTITY}).status_code == 200


def _identity(report: Any) -> str:
    return report["suppression"]["findings"][0]["identity"]


LISTED: dict[str, Any] = {
    "the list": lambda client: _get(client, "/dismissed-findings")["dismissed"][0]["identity"],
    "the report": lambda client: _identity(_get(client, "/database-advisor")),
    "the scan": lambda client: _identity(client.post(f"{API}/database-advisor/scan").json()),
    "the tool on the command line": lambda client: _identity(_cli(client, "get_database_advisor_report")),
    "the scan on the command line": lambda client: _identity(_cli(client, "database_advisor_scan")),
    "the mcp tool": lambda client: _identity(_mcp(client, "get_database_advisor_report")),
}


@pytest.mark.parametrize("listed", LISTED.values(), ids=list(LISTED))
def test_a_dismissal_is_taken_back_with_the_identity_that_is_listed(client: TestClient, listed: Any) -> None:
    _dismiss(client)
    identity = listed(client)
    restored = client.request("DELETE", f"{API}/dismissed-findings", json={"ruleId": RULE, "identity": identity})
    assert restored.status_code == 200
    assert _get(client, "/dismissed-findings")["dismissed"] == []
    assert identity == IDENTITY


def test_the_answers_to_a_dismissal_keep_its_identity_and_hide_its_note(client: TestClient) -> None:
    body = {"ruleId": RULE, "identity": IDENTITY, "note": f"see {GLUED}"}
    answer = client.post(f"{API}/dismissed-findings", json=body).json()["dismissed"]
    assert answer == [{"ruleId": RULE, "identity": IDENTITY, "note": f"see {HIDDEN}"}]


# ---- the other handles ----
def _pool(client: TestClient) -> bool:
    name = _get(client, "/database-connection-pools/pools")["pools"][0]["poolName"]
    path = f"{API}/database-connection-pools/pools/{quote(name, safe='')}/snapshot"
    return client.get(path).status_code == 200


def _migration(client: TestClient) -> bool:
    name = _get(client, "/database-connection-pools/pools")["pools"][0]["beanName"]
    # 400 asks for the confirmation of a database that was found; an unknown one is a 404
    return client.post(f"{API}/alembic/migrate", json={"beanName": name}).status_code == 400


def _alembic_database(client: TestClient) -> bool:
    refreshed = client.post(f"{API}/alembic/refresh").json()["databases"][0]["name"]
    listed = _get(client, "/alembic/migrations")["databases"][0]["name"]
    mcp_listed = _mcp(client, "get_alembic_migrations")["databases"][0]["name"]
    cli_listed = _cli(client, "get_alembic_migrations")["databases"][0]["name"]
    return (
        len({refreshed, listed, mcp_listed, cli_listed}) == 1
        and client.post(f"{API}/alembic/migrate", json={"beanName": refreshed}).status_code == 400
        and client.post(f"{API}/alembic/clean", json={"beanName": listed}).status_code == 403
    )


def _repository(field: str, client: TestClient) -> bool:
    name = _get(client, "/data/repositories")["repositories"][0][field]
    return client.get(f"{API}/data/repositories/{quote(name, safe='')}").status_code == 200


def _setting(client: TestClient) -> bool:
    name = next(p["name"] for p in _get(client, "/config", q="APP_AK")["properties"])
    changed = client.post(f"{API}/config/overrides", json={"name": name, "value": "off"}).status_code == 200
    seen = os.environ[SETTING] == "off"
    removed = client.delete(f"{API}/config/overrides/{name}").status_code == 200
    return changed and seen and removed and os.environ[SETTING] == "on"


def _config_source(client: TestClient) -> bool:
    report = _get(client, "/config", q=CONFIG_SETTING)
    source = report["properties"][0]["source"]
    listed = next(s for s in report["sources"] if s.startswith("default (App_"))
    return (
        source == listed
        and len(_get(client, "/config", source=source)["properties"]) == 1
        and len(_get(client, "/config", source=listed)["properties"]) == 1
    )


def _metric(client: TestClient) -> bool:
    name = next(
        m["name"] for m in _get(client, "/metrics", q="jobs_", limit=500)["meters"] if "created" not in m["name"]
    )
    tags = _get(client, "/metrics/detail", name=name)["availableTags"]
    return (
        bool(tags)
        and _get(client, "/metrics/detail", name=name, tag=f"{TAG_KEY}:{tags[0]['values'][0]}")["totalSamples"] == 1
    )


def _metric_tag_key(client: TestClient) -> bool:
    meter = next(m for m in _get(client, "/metrics", q="jobs_", limit=500)["meters"] if "created" not in m["name"])
    listed = meter["availableTags"][0]["key"]
    tag = _get(client, "/metrics/detail", name=meter["name"])["availableTags"][0]
    chosen = f"{tag['key']}:{tag['values'][0]}"
    return listed == tag["key"] and _get(client, "/metrics/detail", name=meter["name"], tag=chosen)["totalSamples"] == 1


def _listed_tag(client: TestClient) -> bool:
    meters = _get(client, "/metrics", q="jobs_", limit=500)["meters"]
    value = next(m["availableTags"][0]["values"][0] for m in meters if "created" not in m["name"])
    return value == GLUED


def _probe(client: TestClient, path: str) -> bool:
    answer = client.post(f"{API}/http-probe", json={"method": "GET", "path": path.replace("{number}", "7")})
    return answer.json()["status"] == 200


def _mapping(client: TestClient) -> bool:
    pattern = next(r["pattern"] for r in _get(client, "/mappings/flat", q="files")["mappings"])
    explained = _get(client, "/fastapi-security/explain", path=pattern.replace("{number}", "7"))
    return _probe(client, pattern) and explained["matched"]


def _exchange(client: TestClient) -> bool:
    return _probe(client, next(e["path"] for e in _get(client, "/http-exchanges")["exchanges"] if "files" in e["path"]))


def _route(client: TestClient) -> bool:
    row = next(r for r in _get(client, "/http-exchanges/routes")["routes"] if "files" in r["route"])
    exchanges = _get(client, "/http-exchanges", route=row["route"])["exchanges"]
    return bool(exchanges) and bool(_get(client, "/activity", route=row["id"])["entries"])


def _principal(client: TestClient) -> bool:
    name = _get(client, "/security-logs")["events"][0]["principal"]
    return len(_get(client, "/security-logs", principal=name)["events"]) == 1


def _security_event_type(client: TestClient) -> bool:
    report = _get(client, "/security-logs")
    summary_type = report["typeSummaries"][0]["type"]
    event_type = report["events"][0]["type"]
    return summary_type == event_type and len(_get(client, "/security-logs", type=summary_type)["events"]) == 1


def _cache(client: TestClient) -> bool:
    manager, _, name = (
        client.post(f"{API}/cache/clear", json={"all": True, "confirm": True}).json()["caches"][0].partition("/")
    )
    body = {"managerName": manager, "cacheName": name, "confirm": True}
    return client.post(f"{API}/cache/clear", json=body).status_code == 200


def _package(client: TestClient) -> bool:
    names = [d["packageName"] for d in _get(client, "/vulnerabilities")["dependencies"]]
    return PACKAGE in names


def _vulnerability_scan(client: TestClient) -> bool:
    scanned = client.post(f"{API}/vulnerabilities/scan").json()
    cli_scanned = _cli(client, "vulnerabilities_scan")
    dep = next(d for d in scanned["dependencies"] if d["vulnerabilities"])
    cli_dep = next(d for d in cli_scanned["dependencies"] if d["vulnerabilities"])
    key = f"{dep['vulnerabilities'][0]['id']}::pypi:{dep['packageName']}"
    triaged = client.post(f"{API}/vulnerabilities/triage", json={"key": key, "state": "FALSE_POSITIVE"})
    after = next(d for d in _get(client, "/vulnerabilities")["dependencies"] if d["vulnerabilities"])
    client.request("DELETE", f"{API}/vulnerabilities/triage", json={"key": key})
    return (
        dep["packageName"] == cli_dep["packageName"]
        and triaged.status_code == 204
        and after["vulnerabilities"][0]["dismissed"] is True
    )


def _rule(client: TestClient) -> bool:
    path = f"{API}/dismissed-rules/"
    added = client.post(path + quote(f"CVE-2026-12345::pypi:{PACKAGE}", safe="")).json()["dismissed"]
    client.delete(path + quote(added[0], safe=""))
    return _get(client, "/dismissed-rules")["dismissed"] == []


def _listed_dismissed_rule(client: TestClient) -> bool:
    path = f"{API}/dismissed-rules/"
    assert client.post(path + quote(f"CVE-2026-12345::pypi:{PACKAGE}", safe="")).status_code == 200
    listed = _get(client, "/dismissed-rules")["dismissed"]
    removed = client.delete(path + quote(listed[0], safe=""))
    return removed.status_code == 200 and _get(client, "/dismissed-rules")["dismissed"] == []


ROUND_TRIPS: dict[str, Any] = {
    "pool name": _pool,
    "database to migrate": _migration,
    "alembic database": _alembic_database,
    "repository, name": functools.partial(_repository, "beanName"),
    "repository, class": functools.partial(_repository, "repositoryInterface"),
    "setting": _setting,
    "config source": _config_source,
    "metric and tag": _metric,
    "metric tag key": _metric_tag_key,
    "tag of the metric list": _listed_tag,
    "mapping": _mapping,
    "path of an exchange": _exchange,
    "route": _route,
    "principal": _principal,
    "security log type": _security_event_type,
    "cache": _cache,
    "package": _package,
    "vulnerability scan": _vulnerability_scan,
    "dismissed rule": _rule,
    "listed dismissed rule": _listed_dismissed_rule,
}


@pytest.mark.parametrize("works", ROUND_TRIPS.values(), ids=list(ROUND_TRIPS))
def test_a_listed_value_works_when_it_is_sent_back(client: TestClient, works: Any) -> None:
    assert works(client)


# ---- what is kept is the handle alone ----
def test_no_other_field_is_kept() -> None:
    # written out: a field added to the table shows a key, so it is added here and in SECURITY.md too
    assert {listing: sorted(kept) for listing, kept in HANDLES.items()} == {
        "get_loggers": ["name"],
        "get_log_tail": ["logger"],
        "get_config": ["name", "source", "sources"],
        "get_mappings": ["pattern"],
        "get_http_exchanges": ["path"],
        "get_http_routes": ["id", "route"],
        "get_metrics": ["key", "name", "values"],
        "get_data_repositories": ["beanName", "repositoryInterface"],
        "get_database_connection_pools": ["beanName", "poolName"],
        "get_alembic_migrations": ["name"],
        "get_security_logs": ["principal", "type"],
        "get_vulnerabilities_report": ["packageName"],
        "vulnerabilities_scan": ["packageName"],
        "get_database_advisor_report": ["identity"],
        "database_advisor_scan": ["identity"],
        "dismissed_findings": ["identity"],
        "dismissed_rules": ["dismissed"],
        "cache_clear": ["caches"],
    }


def _keys_that_show_it(value: Any, key: str = "") -> set[str]:
    if isinstance(value, dict):
        items = cast("dict[str, Any]", value).items()
        return set().union(*(_keys_that_show_it(item, name) for name, item in items)) if items else set()
    if isinstance(value, list):
        return set().union(*(_keys_that_show_it(item, key) for item in cast("list[Any]", value)))
    return {key} if SECRET in str(value) or AWS in str(value) else set()


@pytest.mark.parametrize("path", [
    "/database-connection-pools/pools", "/database-connection-pools/sizing", "/alembic/migrations",
    "/data/repositories", "/config?limit=500", "/metrics?limit=500", "/mappings/flat", "/http-exchanges",
    "/http-exchanges/routes", "/activity", "/security-logs", "/fastapi-security/endpoints", "/health", "/rest-api",
    "/database-advisor", "/dismissed-findings",
])  # fmt: skip
def test_the_real_answers_show_the_key_in_the_handles_alone(client: TestClient, path: str) -> None:
    _dismiss(client)
    kept = {
        "/database-connection-pools/pools": "get_database_connection_pools",
        "/alembic/migrations": "get_alembic_migrations",
        "/data/repositories": "get_data_repositories",
        "/config?limit=500": "get_config",
        "/metrics?limit=500": "get_metrics",
        "/mappings/flat": "get_mappings",
        "/http-exchanges": "get_http_exchanges",
        "/http-exchanges/routes": "get_http_routes",
        "/security-logs": "get_security_logs",
        "/database-advisor": "get_database_advisor_report",
        "/dismissed-findings": "dismissed_findings",
    }
    expected = HANDLES.get(kept.get(path, ""), frozenset())
    assert _keys_that_show_it(json.loads(client.get(API + path).text)) == expected


# a logger is read in test_outgoing.py; the key in the name of a package has small letters only
READ_ELSEWHERE = {"get_loggers", "get_log_tail", "get_vulnerabilities_report"}
TOOLS = [tool for tool in HANDLES if tool.startswith("get_") and tool not in READ_ELSEWHERE]


@pytest.mark.parametrize("read", [_mcp, _cli], ids=["mcp", "cli"])
@pytest.mark.parametrize("tool", TOOLS)
def test_the_real_answers_of_the_tools_show_it_in_the_handles_alone(client: TestClient, tool: str, read: Any) -> None:
    _dismiss(client)
    assert _keys_that_show_it(read(client, tool)) == HANDLES[tool]
