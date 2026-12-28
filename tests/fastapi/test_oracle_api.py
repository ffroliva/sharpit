"""The ``oracle`` panel over HTTP, MCP and CLI: what each one returns, what it refuses, and what it never shows.

The engines are real SQLAlchemy engines over the stand-in driver of the read-only tests; ``server.log`` holds every
statement that reached the server, ``server.connections`` every connection it gave and ``server.checkouts`` every
connection that left the pool. The pool is warm, so a connection can be borrowed without a trace in the first two.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import logging
import re
import secrets
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.engine.postgresql.fakes import FakeRegistry

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import tools
from sharpit.engine.collectors.oracle import dto, queries, service, sql_objects, sql_sessions, sql_vitals
from sharpit.engine.guard import PANEL_ACCESS_DENIED
from sharpit.engine.masking import MASK, Exposure
from sharpit.engine.panels import PANELS, disabled_reason, read_only_reason
from sharpit.engine.singleflight import SingleFlight
from sharpit.engine.tools04 import oracle as oracle_tools
from sharpit.engine.tools04._dbread import ASYNC_FROM_CLI
from sharpit.fastapi.routes import oracle as oracle_routes

pytestmark = pytest.mark.needs_sqlalchemy
sqlalchemy = pytest.importorskip("sqlalchemy")
double = pytest.importorskip("tests.engine.test_sqla_read_only_oracle")
fake = pytest.importorskip("tests.engine.collectors.oracle.test_oracle_service")

LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api"
URL = f"{API}/oracle"
READ = f"{URL}/read"
CLI = f"{API}/cli/tools/"
MCP = f"{API}/mcp"
DRIVERS = ["oracledb", "oracledb_async"]
MCP_DISABLED = -32000
NO_DRIVER = "No Oracle SQLAlchemy engine is configured, and the python-oracledb driver is not installed."


def _client(*engines: tuple[str, Any], **options: Any) -> tuple[TestClient, Any]:
    app = FastAPI()
    defaults: dict[str, Any] = {"enabled": "ON", "show_banner": False, "config_scan": False, "mcp_enabled": "ON"}
    handle = install(app, **defaults | options)
    handle.context.capture.engine_registry = FakeRegistry(  # type: ignore[assignment]
        *((name, getattr(engine, "sync_engine", engine)) for name, engine in engines)
    )
    return TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False), handle.context


def _app(server: Any, driver: str = "oracledb", **options: Any) -> tuple[TestClient, Any]:
    _ctx, engine = fake._one(server, driver)
    server.connections.clear()
    server.checkouts = []
    pool = getattr(engine, "sync_engine", engine).pool
    sqlalchemy.event.listen(pool, "checkout", lambda *_args: server.checkouts.append(1))
    return _client(("orders", engine), **options)


def _traffic(server: Any) -> tuple[int, int, int]:
    """Statements, new connections and connections taken from the pool: what a refusal leaves at zero."""
    return len(server.log), len(server.connections), len(server.checkouts)


def _tool(client: TestClient, name: str) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}}
    return client.post(MCP, json=body)


def _from_mcp(client: TestClient) -> Any:
    return json.loads(_tool(client, "get_oracle_report").json()["result"]["content"][0]["text"])


def _from_cli(client: TestClient, name: str) -> Any:
    return client.post(CLI + name, json={}).json()


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Decide whether python-oracledb is installed, on a machine that has it and on one that does not."""

    def decide(present: bool) -> None:
        real = importlib.metadata.distribution

        def distribution(name: str) -> Any:
            if name != "oracledb":
                return real(name)
            if present:
                return SimpleNamespace(version="4.0.0")
            raise importlib.metadata.PackageNotFoundError(name)

        monkeypatch.setattr(importlib.metadata, "distribution", distribution)

    return decide


def _panel(client: TestClient) -> dict[str, Any]:
    return next(p for p in client.get(f"{API}/panels").json()["panels"] if p["id"] == "oracle")


# --- the report and the read -----------------------------------------------------------------------------------------


# ported: OracleControllerTests.mvcReadsOnlyOnPostAndSharesTheEngineCache
def test_only_a_post_reads_and_the_report_is_shared() -> None:
    client, ctx = _client()
    registry = ctx.capture.engine_registry
    first = client.get(URL)
    assert first.status_code == 200
    assert first.json()["status"] == "NOT_READ"
    assert first.json()["dataSources"] == []
    assert registry.calls == 0
    assert client.get(READ).status_code == 405
    assert registry.calls == 0
    read = client.post(READ)
    assert read.status_code == 200
    assert read.json()["status"] == "DISABLED"
    assert client.get(URL).json() == read.json()
    assert registry.calls == 1


@pytest.mark.parametrize("driver", DRIVERS)
def test_the_three_surfaces_return_the_report_of_one_read(driver: str) -> None:
    server = fake._server()
    client, _ctx = _app(server, driver)
    read = client.post(READ).json()
    asked = len(server.log)
    assert read["status"] == "READ"
    assert list(read) == list(dto.InsightReport.__annotations__)
    assert [section["id"] for section in read["dataSources"][0]["sections"]] == [
        "vital-signs",
        "sessions",
        "statements",
        "waits",
        "tables",
        "indexes",
        "storage",
        "settings",
    ]
    assert client.get(URL).json() == read
    assert _from_cli(client, "get_oracle_report") == read
    assert _from_mcp(client) == read
    assert len(server.log) == asked


def test_the_read_tool_answers_with_a_summary() -> None:
    client, _ctx = _app(fake._server())
    summary = _from_cli(client, "oracle_read")
    report = client.get(URL).json()
    source = report["dataSources"][0]
    assert list(summary) == [
        "reportTool",
        "status",
        "message",
        "readAt",
        "dataSourcesRead",
        "truncated",
        "dataSources",
        "diagnostics",
        "limitations",
    ]
    assert summary["reportTool"] == "get_oracle_report"
    assert summary["diagnostics"] == len(report["diagnostics"])
    assert {key: summary[key] for key in ("status", "message", "readAt", "dataSourcesRead", "truncated")} == {
        key: report[key] for key in ("status", "message", "readAt", "dataSourcesRead", "truncated")
    }
    assert summary["dataSources"] == [
        {
            "name": "orders",
            "status": "READ",
            "message": None,
            "truncated": False,
            "sections": [
                {key: section[key] for key in ("id", "status", "reason", "rowCount", "truncated")}
                for section in source["sections"]
            ],
        }
    ]


def test_an_async_engine_is_not_read_outside_the_applications_loop() -> None:
    server = fake._server()
    _client_, ctx = _app(server, "oracledb_async")
    read = [tool for tool in tools.TOOLS if tool.name == "oracle_read"]
    assert len(read) == 1
    answer = read[0].handler(tools.CallContext(ctx, {}), {})
    assert (answer["status"], answer["message"]) == ("DISABLED", ASYNC_FROM_CLI)
    assert _traffic(server) == (0, 0, 0)


def _on_a_closed_loop(ctx: Any) -> Any:
    closed = asyncio.new_event_loop()
    closed.close()
    call = tools.CallContext(ctx, {}, SimpleNamespace(current_loop=lambda: closed))
    return tools.call_tool(call, "oracle_read", {}, via="cli")


def test_a_closed_event_loop_leaves_a_synchronous_engine_readable() -> None:
    _client_, ctx = _app(fake._server())
    assert _on_a_closed_loop(ctx)["status"] == "READ"


def test_a_closed_event_loop_leaves_an_async_engine_unread() -> None:
    server = fake._server()
    _client_, ctx = _app(server, "oracledb_async")
    assert _on_a_closed_loop(ctx)["message"] == ASYNC_FROM_CLI
    assert _traffic(server) == (0, 0, 0)


def test_the_limits_of_the_settings_bound_the_read() -> None:
    server = fake._server()
    columns, _rows = server.answers[sql_objects.WAIT_EVENTS_CONTAINER]
    server.answers[sql_objects.WAIT_EVENTS_CONTAINER] = columns, [("Commit", "a", 5, 0, 9), ("Commit", "b", 5, 0, 8)]
    client, _ctx = _app(server, oracle_max_waits=1)
    report = client.post(READ).json()
    assert [wait["event"] for wait in report["dataSources"][0]["waitEvents"]] == ["a"]
    assert report["truncated"] is True


# --- refusals: no connection is opened -------------------------------------------------------------------------------


@pytest.mark.parametrize("options", [{"read_only": True}, {"panels": {"oracle": {"read_only": True}}}])
def test_a_read_only_panel_refuses_the_read_and_serves_the_report(options: dict[str, Any]) -> None:
    server = fake._server()
    client, _ctx = _app(server, **options)
    refused, reason = client.post(READ), read_only_reason("oracle", "read_only" in options)
    assert refused.status_code == 403
    assert refused.json()["error"] == PANEL_ACCESS_DENIED
    assert refused.json()["reason"] == reason
    tool = client.post(CLI + "oracle_read", json={})
    assert tool.status_code == 403
    assert reason in tool.text
    assert client.get(URL).status_code == 200
    assert _from_cli(client, "get_oracle_report")["status"] == "NOT_READ"
    assert _from_mcp(client)["status"] == "NOT_READ"
    assert _traffic(server) == (0, 0, 0)


def test_a_disabled_panel_refuses_everything() -> None:
    server = fake._server()
    client, _ctx = _app(server, panels={"oracle": {"enabled": False}})
    reason = disabled_reason("oracle")
    for response in (client.get(URL), client.post(READ)):
        assert response.status_code == 403
        assert response.json()["reason"] == reason
    for name in ("get_oracle_report", "oracle_read"):
        response = client.post(CLI + name, json={})
        assert response.status_code == 403
        assert reason in response.text
    assert reason in _tool(client, "get_oracle_report").text
    assert _traffic(server) == (0, 0, 0)


# ported: McpToolCatalogTests.oracleCachedReadAndActionShareThePanelOnEveryStack
def test_the_report_and_the_read_belong_to_the_panel() -> None:
    assert {(tool.name, tool.action, tool.on_mcp) for tool in tools.TOOLS if tool.panel == "oracle"} == {
        ("oracle_read", True, False),
        ("get_oracle_report", False, True),
    }
    assert {name: command for name, command in tools.COMMANDS.items() if "oracle" in name} == {
        "oracle_read": "db oracle read",
        "get_oracle_report": "db oracle report",
    }


def test_the_read_is_not_a_tool_of_an_agent() -> None:
    server = fake._server()
    client, _ctx = _app(server)
    listed = client.post(MCP, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]["tools"]
    names = [tool["name"] for tool in listed]
    assert "get_oracle_report" in names
    assert "oracle_read" not in names
    assert "Unknown tool" in _tool(client, "oracle_read").text
    assert _traffic(server) == (0, 0, 0)


def test_the_tools_need_mcp_and_the_command_line_enabled() -> None:
    server = fake._server()
    client, _ctx = _app(server, mcp_enabled="OFF", cli_enabled="OFF")
    refused = _tool(client, "get_oracle_report")
    assert refused.status_code == 200  # JSON-RPC answers its errors in the body
    assert refused.json()["error"]["code"] == MCP_DISABLED
    for name in ("get_oracle_report", "oracle_read"):
        assert client.post(CLI + name, json={}).status_code == 503
    assert _traffic(server) == (0, 0, 0)


@pytest.mark.parametrize(
    "headers", [{"Sec-Fetch-Site": "cross-site"}, {"Host": "evil.example"}, {"X-Real-IP": "1.2.3.4"}]
)
def test_the_guard_refuses_a_foreign_request_before_the_read(headers: dict[str, str]) -> None:
    server = fake._server()
    client, _ctx = _app(server)
    for path in (READ, CLI + "oracle_read"):
        assert client.post(path, json={}, headers=headers).status_code == 403
    assert client.get(URL).json()["status"] == "NOT_READ"
    assert _traffic(server) == (0, 0, 0)


def test_a_second_read_is_refused_while_one_runs() -> None:
    server = fake._server()
    client, ctx = _app(server)
    release = ctx.lazy("singleflight:oracle-read", SingleFlight).try_acquire("oracle-read")
    http, tool = client.post(READ), client.post(CLI + "oracle_read", json={})
    release()
    assert http.status_code == 409
    assert tool.status_code == 409
    assert _traffic(server) == (0, 0, 0)
    assert client.post(READ).json()["status"] == "READ"


@pytest.mark.parametrize(
    ("module", "function", "ask"),
    [
        (oracle_routes, "read_oracle", lambda client: client.post(READ)),
        (oracle_tools, "read_oracle", lambda client: client.post(CLI + "oracle_read", json={})),
        (oracle_tools, "oracle_report", lambda client: _tool(client, "get_oracle_report")),
    ],
    ids=["http", "cli", "mcp"],
)
def test_a_handler_that_only_borrows_a_pooled_connection_is_counted(
    monkeypatch: pytest.MonkeyPatch, module: Any, function: str, ask: Callable[[TestClient], Any]
) -> None:
    """The control of the refusals: such a handler opens no connection and sends no statement."""
    server = fake._server()
    client, ctx = _app(server)
    real = getattr(module, function)

    def borrows(ctx: Any) -> Any:
        ctx.capture.engine_registry.engines()[0][1].pool.connect().close()
        return real(ctx)

    monkeypatch.setattr(module, function, borrows)
    release = ctx.lazy("singleflight:oracle-read", SingleFlight).try_acquire("oracle-read")
    ask(client)
    release()
    assert _traffic(server) == (0, 0, 1)


# --- other methods, other paths --------------------------------------------------------------------------------------

GATES: dict[str, dict[str, Any]] = {
    "read-only": {"read_only": True},
    "disabled": {"panels": {"oracle": {"enabled": False}}},
}
SPELLINGS = ["/oracle/read", "/oracle/read/", "/oracle//read", "/oracle/%72ead", "/oracle/read;x"]


@pytest.fixture(scope="module")
def consoles() -> dict[str, tuple[Any, TestClient, Any]]:
    """An open, a read-only and a disabled panel; no test here changes them."""
    servers = {name: fake._server() for name in ("open", *GATES)}
    return {name: (server, *_app(server, **GATES.get(name, {}))) for name, server in servers.items()}


@pytest.fixture(scope="module")
def elsewhere() -> dict[str, tuple[Any, TestClient]]:
    """The two gates on consoles that are mounted under a path of the application's choice."""
    servers = {gate: fake._server() for gate in GATES}
    paths = {"path": "/dev/console", "api_path": "/dev/console/api"}
    return {gate: (server, _app(server, **paths, **GATES[gate])[0]) for gate, server in servers.items()}


@pytest.mark.parametrize(
    ("method", "path", "answers"),
    [  # the status of a panel that is open, read-only and disabled
        ("HEAD", URL, [200, 200, 403]),
        ("OPTIONS", URL, [405, 405, 403]),
        ("HEAD", READ, [405, 405, 403]),
        ("OPTIONS", READ, [405, 405, 403]),
        ("PUT", READ, [405, 403, 403]),
        ("GET", URL + "/", [307, 307, 403]),
        ("POST", READ + "/", [307, 403, 403]),
        ("POST", f"{URL}//read", [404, 403, 403]),
        ("OPTIONS", CLI + "oracle_read", [405, 405, 405]),
        ("POST", CLI + "oracle_read/", [307, 307, 307]),
    ],
)
def test_only_the_exact_post_reads(consoles: Any, method: str, path: str, answers: list[int]) -> None:
    before = [_traffic(server) for server, _client_, _ctx in consoles.values()]
    assert [client.request(method, path).status_code for _server, client, _ctx in consoles.values()] == answers
    assert [_traffic(server) for server, _client_, _ctx in consoles.values()] == before


@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize("path", SPELLINGS)
def test_no_spelling_of_the_path_passes_a_gate(consoles: Any, gate: str, path: str) -> None:
    server, client, _ctx = consoles[gate]
    before = _traffic(server)
    assert client.post(API + path).status_code == 403
    assert _traffic(server) == before


@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize("path", SPELLINGS)
def test_a_console_under_another_path_keeps_its_gates(elsewhere: Any, gate: str, path: str) -> None:
    server, client = elsewhere[gate]
    before = _traffic(server)
    assert client.post(f"/dev/console/api{path}").status_code == 403
    assert _traffic(server) == before


@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize("path", SPELLINGS)
def test_an_application_mounted_twice_keeps_its_gates(consoles: Any, gate: str, path: str) -> None:
    server, client, _ctx = consoles[gate]
    outer, before = FastAPI(), _traffic(server)
    outer.mount("/one", client.app)
    outer.mount("/two", client.app)
    outside = TestClient(outer, base_url="http://localhost", client=LOCAL, follow_redirects=False)
    assert [outside.post(f"{mount}{API}{path}").status_code for mount in ("/one", "/two")] == [403, 403]
    assert _traffic(server) == before


@pytest.mark.parametrize("gate", GATES)
def test_a_closed_event_loop_passes_no_gate(consoles: Any, gate: str) -> None:
    server, _client_, ctx = consoles[gate]
    before = _traffic(server)
    with pytest.raises(tools.ToolCallError) as refused:
        _on_a_closed_loop(ctx)
    assert refused.value.status == 403
    assert _traffic(server) == before


def test_an_inactive_console_has_no_oracle_path() -> None:
    client, _ctx = _client()
    assert client.get(URL).status_code == 200
    app = FastAPI()
    install(app, enabled="OFF", show_banner=False)
    inactive = TestClient(app, base_url="http://localhost", client=LOCAL)
    assert inactive.get(URL).status_code == 404
    assert inactive.post(READ).status_code == 404


# --- when the panel is available -------------------------------------------------------------------------------------


def _engine_of(dialect: str) -> Any:
    return SimpleNamespace(dialect=SimpleNamespace(name=dialect, is_async=False), pool=object())


# ported: OraclePanelAvailabilityTests.onlyOracleDeclarationsAreAccepted
@pytest.mark.parametrize(
    ("dialects", "available"),
    [(["oracle"], True), (["sqlite"], False), (["postgresql", "mysql"], False), (["postgresql", "oracle"], True)],
)
def test_the_panel_is_available_with_an_oracle_engine(installed: Any, dialects: list[str], available: bool) -> None:
    installed(False)
    panel = _panel(_client(*((name, _engine_of(name)) for name in dialects))[0])
    assert panel["available"] is available
    assert panel["unavailableReason"] == (None if available else NO_DRIVER)


# ported: OraclePanelAvailabilityTests.missingDatasourceHasAnExplicitJdbcRequirement
def test_without_an_engine_and_a_driver_the_panel_says_what_is_missing(installed: Any) -> None:
    installed(False)
    panel = _panel(_client()[0])
    assert panel["available"] is False
    assert panel["unavailableReason"] == NO_DRIVER


# ported: OraclePanelAvailabilityTests.sidebarDoesNotInstantiateALazyDatasource
def test_the_list_of_panels_opens_no_connection(installed: Any) -> None:
    installed(False)
    server = fake._server()
    client, _ctx = _app(server)
    assert _panel(client)["available"] is True
    assert _traffic(server) == (0, 0, 0)


# ported: OraclePanelAvailabilityTests.unknownUrlRemainsACandidateWhenTheDriverIsPresent
@pytest.mark.parametrize("dialects", [[], ["postgresql"]])
def test_an_engine_that_did_not_connect_yet_stays_possible_with_the_driver(installed: Any, dialects: list[str]) -> None:
    installed(True)
    panel = _panel(_client(*((name, _engine_of(name)) for name in dialects))[0])
    assert panel["available"] is True


def test_without_sqlalchemy_the_panel_gives_that_reason(monkeypatch: pytest.MonkeyPatch, installed: Any) -> None:
    installed(True)
    client, _ctx = _client()
    monkeypatch.setattr(service.sqla, "unavailable_reason", lambda: "SQLAlchemy is not installed")
    assert _panel(client)["unavailableReason"] == "SQLAlchemy is not installed"


# --- real applications: how the engines are found --------------------------------------------------------------------


def _installed(*engines: Any, **options: Any) -> TestClient:
    app = FastAPI()
    install(app, enabled="ON", show_banner=False, config_scan=False, engines=list(engines), **options)
    return TestClient(app, base_url="http://localhost", client=LOCAL)


def test_an_application_with_only_this_panel_still_sees_its_engine() -> None:
    server = fake._server()
    _ctx, engine = fake._one(server)
    off = {p.id: {"enabled": False} for p in PANELS if p.implemented and p.id != "oracle"}
    with _installed(panels=off) as client:
        engine.connect().close()
        report = client.post(READ).json()
    assert report["status"] == "READ"


def test_only_the_oracle_engines_of_several_are_read() -> None:
    first, second = fake._server(), fake._server()
    engines = [fake._one(first)[1], sqlalchemy.create_engine("sqlite://"), fake._one(second)[1]]
    with _installed(*engines) as client:
        response = client.post(READ)
    assert response.status_code == 200
    assert response.json()["status"] == "READ"
    assert [source["status"] for source in response.json()["dataSources"]] == ["READ", "READ"]


def test_an_application_with_another_database_gets_a_reason() -> None:
    with _installed(sqlalchemy.create_engine("sqlite://")) as client:
        response = client.post(READ)
    assert response.status_code == 200
    assert response.json()["status"] == "DISABLED"
    assert response.json()["message"] == "No supported Oracle SQLAlchemy engine was found."


# --- what is never shown ---------------------------------------------------------------------------------------------

_COLUMN = re.compile(r"(?:\bAS )?([a-z_#0-9]+)$")
WORDS = re.compile(r"\S+").findall
# what the server sends as a number; a column that is not here holds a text and is filled with a secret
NUMBERS = frozenset(
    WORDS(
        "sid serial# wait_time_micro last_call_et blocking_instance blocking_session final_blocking_instance"
        " final_blocking_session row_wait_obj# age_seconds used_ublk used_urec stat_id open_cursors id1 id2"
        " lmode request block ctime object_id plan_hash_value force_matching_signature version_count"
        " executions parse_calls fetches rows_processed elapsed_time cpu_time user_io_wait_time"
        " concurrency_wait_time application_wait_time buffer_gets disk_reads sorts total_waits total_timeouts"
        " time_waited_micro num_rows blocks inserts updates deletes total_bytes stat_value orphaned blevel"
        " leaf_blocks distinct_keys clustering_factor unusable_partitions position column_position"
        " total_access_count total_exec_count total_rows_returned block_size used_blocks max_blocks"
        " used_percent allocated_bytes max_bytes any_autoextensible allocated_space free_space"
        " quota_used_bytes quota_max_bytes used_bytes undoblks txncount maxquerylen ssolderrcnt nospaceerrcnt"
        " tuned_undoretention instance_number con_id total_size current_utilization max_utilization bytes"
        " invalid_count"
    )
)
# a second row for the statements whose rows count only with one of these values
NAMED: dict[str, dict[str, Any]] = {
    sql_sessions.SESSIONS: {"state": "WAITING", "blocking_session_status": "VALID"},
    sql_sessions.CONTENDING_LOCKS: {"lock_type": "TM"},
    sql_vitals.RESOURCE_LIMITS: {"resource_name": "processes"},
    sql_vitals.TIME_MODEL_CONTAINER: {"stat_name": "DB time", "value": 1},
    sql_vitals.SYSSTAT_CONTAINER: {"name": "physical reads", "value": 1},
    sql_vitals.SGA_INFO: {"name": "Shared Pool Size"},
    sql_vitals.PGA_STAT: {"name": "total PGA inuse", "value": 1},
    sql_vitals.PARAMETERS: {"name": "undo_tablespace"},
    sql_vitals.NLS_PARAMETERS: {"name": "NLS_SORT"},
    sql_objects.SEGMENT_STATISTICS: {"statistic_name": "logical reads"},
}
# The forms a password takes in a text. A connection string hides it under every exposure; a token that stands alone is
# recognised by the masker, which ``FULL`` switches off.
CONNECTION = {
    "a password": "password={}",
    "a login": "scott/{}@db/app",
    "a URL": "oracle+oracledb://scott:{}@db/app",
    "a statement": "ALTER USER u IDENTIFIED BY {}",
}
EXPOSURES = ["METADATA_ONLY", "MASKED", "FULL"]
FORMS = [(exposure, form) for exposure in EXPOSURES for form in CONNECTION] + [
    ("METADATA_ONLY", "a token"),
    ("MASKED", "a token"),
]


def _columns(sql: str) -> list[str]:
    """The names of the outermost list of ``sql``."""
    listed, depth, part = list[str](), 0, ""
    for piece in re.split(r"([(),]|\bFROM\b)", sql.split("SELECT", 1)[1]):
        if piece == "FROM" and not depth:
            break
        depth += {"(": 1, ")": -1}.get(piece, 0)
        if piece == "," and not depth:
            listed.append(part)
            part = ""
        else:
            part += piece
    return [_COLUMN.search(column.strip())[1] for column in [*listed, part]]  # type: ignore[index]


def _marked(column: str) -> str:
    # an index is matched with its use only when it belongs to the schema of the session
    column = "current_schema" if column == "schema_name" else column
    return "shown" + "".join(char for char in column if char.isalpha())


def _full(server: Any, text: str) -> Any:
    """Fill every text column of every statement of the panel, the session and the server's own name included."""
    for sql in fake._sent():
        row = {column: 1 if column in NUMBERS else f"{_marked(column)} {text}" for column in _columns(sql)}
        if sql == queries.VERSION_V_DOLLAR:
            row["banner"] = f"Oracle AI Database 26ai Free Release 23.26.0.0.0 {row['banner']}"
        if "product" in row:  # what the panel reads when V$VERSION is refused
            row |= {"product": f"Oracle Database {row['product']}", "version": f"23.26.0.0.0 {row['version']}"}
        if "version_full" in row:
            row["version_full"] = f"23.26.0.0.0 {row['version_full']}"
        if "sql_text" in row and not text.startswith("ALTER USER"):
            row["sql_text"] = f"SELECT {_marked('sql_text')} FROM t WHERE c = '{text}' /* {text} */"
        elif "sql_text" in row:
            row["sql_text"] = text
        named = [row | NAMED[sql]] if sql in NAMED else []
        server.answers[sql] = list(row), [tuple(values.values()) for values in [*named, row]]
    return server


def _answers(client: TestClient) -> str:
    """The texts of the read and of every way to get the report."""
    responses = [client.post(READ), client.get(URL), _tool(client, "get_oracle_report")]
    responses += [client.post(CLI + name, json={}) for name in ("get_oracle_report", "oracle_read")]
    assert [response.status_code for response in responses] == [200] * 5
    return "\n".join(response.text for response in responses)


# What the server sends and the report leaves out: what only selects or joins rows, what the panel reads as a flag, and
# the product, which is asked for when V$VERSION is refused.
HIDDEN = set(
    WORDS(
        "addr blocking_session_status column_name constraint_name database_status edition"
        " index_stats_collection_type index_stats_enabled initial_allocation isdefault ismodified"
        " ispdb_modifiable limit_value object_type open_mode open_time_iso orphaned_entries parallel"
        " partitioned privilege product resizeable restricted segment_name segment_type startup_time_iso"
        " statistic_name taddr temporary truncated unit version version_full"
    )
)


@pytest.mark.parametrize("exposure", ["MASKED", "FULL"])
def test_the_texts_that_the_next_test_fills_reach_the_report(exposure: str) -> None:
    client, _ctx = _app(_full(fake._server(), "plain"), expose_values=exposure)
    answers = _answers(client)
    texts = {column for sql in fake._sent() for column in _columns(sql) if column not in NUMBERS}
    assert {column for column in texts if _marked(column) not in answers} == HIDDEN


@pytest.mark.parametrize(("exposure", "form"), FORMS)
def test_a_password_in_any_text_of_the_server_is_never_shown(
    exposure: str, form: str, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "gh" + "p_" + secrets.token_hex(18)
    caplog.set_level(logging.DEBUG)
    client, _ctx = _app(_full(fake._server(), CONNECTION.get(form, "{}").format(secret)), expose_values=exposure)
    answers = _answers(client)
    assert client.get(URL).json()["dataSources"][0]["statements"] != []
    assert MASK in answers
    assert secret not in answers
    assert secret not in caplog.text


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.METADATA_ONLY])
def test_a_report_of_a_wider_exposure_is_never_served(exposure: Exposure) -> None:
    client, ctx = _app(_full(fake._server(), "plain"), expose_values="FULL")
    marker = _marked("module")
    assert marker in client.post(READ).text
    fake._expose(ctx, exposure)
    answers = {
        "http": client.get(URL).text,
        "cli": client.post(CLI + "get_oracle_report", json={}).text,
        "mcp": _tool(client, "get_oracle_report").text,
    }
    assert [way for way, text in answers.items() if marker in text] == []
    assert [way for way, text in answers.items() if service.POLICY_CHANGED not in text] == []


def _denied(text: str) -> Exception:
    """A refusal of the driver whose message is ``text``."""

    class Info(double._Info):
        def __str__(self) -> str:
            return f"{self.full_code}: {text}"

    return double._DatabaseError(Info("ORA-00942"))


@pytest.mark.parametrize(("exposure", "form"), FORMS)
def test_a_password_in_the_name_of_the_product_is_never_shown(exposure: str, form: str) -> None:
    secret = "gh" + "p_" + secrets.token_hex(18)
    server = _full(fake._server(), CONNECTION.get(form, "{}").format(secret))
    server.answers[queries.VERSION_V_DOLLAR] = _denied("refused")
    client, _ctx = _app(server, expose_values=exposure)
    answers = _answers(client)
    assert _marked("product") in answers
    assert secret not in answers


@pytest.mark.parametrize("exposure", EXPOSURES)
def test_the_text_of_an_error_is_never_shown(exposure: str, caplog: pytest.LogCaptureFixture) -> None:
    secret = "gh" + "p_" + secrets.token_hex(18)
    caplog.set_level(logging.DEBUG)
    server = fake._server()
    for sql in fake._sent():
        if sql not in (queries.VERSION_V_DOLLAR, queries.SESSION_CONTEXT):
            server.answers[sql] = _denied(f"password={secret} {secret}")
    client, _ctx = _app(server, expose_values=exposure)
    answers = _answers(client)
    assert "statements" in answers
    assert secret not in answers
    assert secret not in caplog.text
