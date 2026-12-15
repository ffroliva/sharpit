"""A full ``POST /mysql/read`` on the fake engine: the collected sections and the truncation reach the report."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.engine.collectors.mysql.fakes import FakeMySqlConnection, FakeMySqlEngine, FakeRegistry

from fastapi import FastAPI
from sharpit import install

pytestmark = pytest.mark.needs_sqlalchemy
pytest.importorskip("sqlalchemy")

LOCAL = ("127.0.0.1", 50000)
READ = "/sharpit/api/mysql/read"
SESSION = {
    "id": 1,
    "user": "app",
    "host": "localhost",
    "db": "app",
    "command": "Sleep",
    "time": 0,
    "state": None,
    "info": None,
    "current_statement": None,
}


def _read(engine: Any, **options: Any) -> dict[str, Any]:
    app = FastAPI()
    handle = install(app, **{"enabled": "ON", "show_banner": False, "config_scan": False, **options})
    handle.context.capture.engine_registry = FakeRegistry(("primary", engine))
    client = TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False)
    return client.post(READ).json()


def test_full_read_reports_read_status() -> None:
    report = _read(FakeMySqlEngine())
    assert report["status"] == "READ"


def test_full_read_reports_nine_sections() -> None:
    report = _read(FakeMySqlEngine())
    assert len(report["dataSources"][0]["sections"]) == 9


def test_mysql_report_emits_v27_fields_and_cached_get_runs_no_sql() -> None:
    # ported: MySqlDtoTests.reportOwnsItsCollectionsAndKeepsUnknownTimestamps
    engine = FakeMySqlEngine()
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    handle.context.capture.engine_registry = FakeRegistry(("primary", engine))
    client = TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False)

    response = client.post(READ)
    assert response.status_code == 200
    report = response.json()
    datasource = report["dataSources"][0]
    expected_fields = {
        "name",
        "schemaName",
        "serverVersion",
        "serverFlavor",
        "account",
        "status",
        "message",
        "readStartedAt",
        "readAt",
        "capabilities",
        "sections",
        "vitalSigns",
        "sessions",
        "lockWaits",
        "statements",
        "indexes",
        "tables",
        "innodb",
        "replication",
        "settings",
        "changes",
        "truncated",
    }
    assert expected_fields <= datasource.keys()
    assert datasource["schemaName"] == "app"
    assert datasource["serverVersion"] == "8.4.0"
    assert datasource["account"] == "app@localhost"
    assert {"id", "title", "status", "reason", "hint", "scope", "rowCount", "truncated"} <= set(
        datasource["sections"][0]
    )
    assert datasource["sections"][0]["id"] == "vital-signs"
    assert datasource["sections"][0]["scope"] == "SERVER"
    assert set(datasource["vitalSigns"][0]) == {"id", "label", "value", "unit", "scope", "source"}

    sql_count = len(engine.conn.sql)
    cached = client.get("/sharpit/api/mysql")

    assert cached.status_code == 200
    assert cached.json() == report
    assert len(engine.conn.sql) == sql_count


def test_row_cap_truncation_reaches_report() -> None:
    conn = FakeMySqlConnection().with_rows("SESSIONS", SESSION, {**SESSION, "id": 2})
    report = _read(FakeMySqlEngine(conn), mysql_max_sessions=1)
    assert report["truncated"] is True


def test_row_cap_truncation_makes_read_partial() -> None:
    conn = FakeMySqlConnection().with_rows("SESSIONS", SESSION, {**SESSION, "id": 2})
    report = _read(FakeMySqlEngine(conn), mysql_max_sessions=1)
    assert report["status"] == "PARTIAL"
