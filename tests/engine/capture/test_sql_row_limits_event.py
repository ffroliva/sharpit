"""Tests for the capture-time ``rowLimits`` verdict on ``sql`` journal events (L3.6, #301)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402
from tests.masking import sql_corpus  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla, sqltext  # noqa: E402
from sharpit.engine.capture.journal import RuntimeJournal  # noqa: E402
from sharpit.engine.capture.sqltrace import SqlTraceRecorder  # noqa: E402
from sharpit.engine.masking import Exposure, Masker  # noqa: E402
from sharpit.engine.sqltext import (  # noqa: E402
    ROW_LIMIT_NON_NULL_VALUES,
    ROW_LIMIT_VALUES,
    Dialect,
    analyze_row_limits,
    row_limit_verdict,
)

pytestmark = pytest.mark.needs_sqlalchemy

LOCAL = ("127.0.0.1", 50000)
MISSING = object()
PORTED_STATEMENTS = (
    "select p1_0.id from owner p1_0 limit ? offset ?",
    "select p1_0.id from owner p1_0 order by p1_0.id limit ? offset ?",
    "select id from owner limit ?, ?",
    "select id from owner limit 0, 20",
    "select id from owner limit 5, 1",
    "select id from owner where name like ? limit 1",
    "select id from owner limit 10",
    "select id from owner limit all",
    "select id from owner fetch first ? rows only",
    "select top (10) id from owner",
    "select id from a union select id from b limit ?",
    "select count(*) from owner limit ?",
    "select c1_0.id from c c1_0 where c1_0.a=? and c1_0.b=? limit ?",
    "select id from owner where name like ? limit ? offset ?…",
    "select id from owner where name = 'abc limit ?",
    "insert into owner (name) values (?)",
    "",
)


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _install(**options: Any) -> tuple[FastAPI, Any, Any]:
    app = FastAPI()
    engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=sa.pool.StaticPool,
    )
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        **options,
    )
    return app, handle, engine


def _walk_json(node: object, keys: set[str], strings: set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            keys.add(str(key))
            _walk_json(value, keys, strings)
    elif isinstance(node, list):
        for item in node:
            _walk_json(item, keys, strings)
    elif isinstance(node, str):
        strings.add(node)


# derived: scenario S1 (verdict membership over masking SQL corpus seed 11 + ported statements)
def test_row_limits_value_is_a_member_of_the_frozen_set() -> None:
    recorder = SqlTraceRecorder(Masker(Exposure.MASKED, True))
    seen: set[str | None] = set()
    corpus_pairs = (
        (sql_corpus.GENERIC, Dialect.SQLITE),
        (sql_corpus.MYSQL, Dialect.MYSQL_FAMILY),
        (sql_corpus.POSTGRESQL, Dialect.POSTGRESQL),
    )
    for corpus_dialect, dialect in corpus_pairs:
        for row in sql_corpus.rows(11, 250, corpus_dialect):
            direct = row_limit_verdict(analyze_row_limits(row.text, dialect))
            assert direct in ROW_LIMIT_VALUES
            seen.add(direct)
            cached = recorder.row_limits(row.text, dialect, truncated=False)
            assert cached in ROW_LIMIT_VALUES
            shortened = recorder.row_limits(row.text, dialect, truncated=True)
            assert shortened in ROW_LIMIT_VALUES
            seen.add(shortened)

    for sql in PORTED_STATEMENTS:
        for dialect in (Dialect.POSTGRESQL, Dialect.MYSQL_FAMILY, Dialect.SQLITE):
            code = row_limit_verdict(analyze_row_limits(sql, dialect))
            assert code in ROW_LIMIT_VALUES
            seen.add(code)

    assert "paged" in seen
    assert "set-operation" in seen
    assert "unreadable:shortened" in seen
    assert None in seen


# derived: Task 3 Step 1 (sqlite engine through install emits rowLimits == "paged")
def test_sql_event_carries_row_limits_for_a_paged_select() -> None:
    _, handle, engine = _install()
    with engine.begin() as conn:
        conn.execute(sa.text("create table owner (id integer primary key, name text)"))
        conn.execute(sa.text("select id from owner where id > :id limit 10"), {"id": 0})
        conn.execute(sa.text("select id from owner where id = :id limit 10"), {"id": 1})

    journal = handle.context.capture.journal
    assert journal is not None
    selects = [r for r in journal.records("sql") if str(r["sql"]).startswith("select")]
    assert len(selects) == 2
    assert selects[0].get("rowLimits", MISSING) == "paged"
    assert selects[1].get("rowLimits", MISSING) is None


# derived: Task 3 Step 1 & scenario trace 2 (2,500-char paged SELECT with max_sql_length=2000 -> unreadable:shortened)
def test_truncated_statement_is_unreadable_shortened() -> None:
    _, handle, engine = _install(sql_trace_max_sql_length=2000)
    columns = ", ".join(f"id as col_{index:04d}" for index in range(220))
    long_select = f"select {columns} from owner where id > :id limit 10"
    assert len(long_select) > 2000
    long_insert_columns = ", ".join("'x'" for _ in range(700))
    long_non_query = f"create temp table offset_pad as values ({long_insert_columns})"
    assert len(long_non_query) > 2000

    with engine.begin() as conn:
        conn.execute(sa.text("create table owner (id integer primary key)"))
        conn.execute(sa.text(long_select), {"id": 0})
        conn.execute(sa.text(long_non_query))

    journal = handle.context.capture.journal
    assert journal is not None
    records = journal.records("sql")
    select_record = next(r for r in records if str(r["sql"]).startswith("select"))
    create_record = next(r for r in records if str(r["sql"]).startswith("create temp"))
    assert select_record.get("rowLimits") == "unreadable:shortened"
    assert create_record.get("rowLimits") is None


# derived: scenario S10 & R4/R5 (UNSUPPORTED and statements without row-limit words never call analyze_row_limits)
def test_unsupported_dialect_is_never_analysed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Dialect]] = []
    real_analyze = sqltext.analyze_row_limits

    def spy(sql: str | None, dialect: Dialect = Dialect.POSTGRESQL) -> sqltext.RowLimitAnalysis:
        calls.append((sql or "", dialect))
        return real_analyze(sql, dialect)

    monkeypatch.setattr(sqltext, "analyze_row_limits", spy)
    recorder = SqlTraceRecorder(Masker(Exposure.MASKED, True))

    assert recorder.row_limits("select top 10 id from owner", Dialect.UNSUPPORTED) is None
    assert recorder.row_limits("select id from owner where name = 'unclosed", Dialect.SQLITE) is None
    assert calls == []

    assert recorder.row_limits("select id from owner where id > ? limit 10", Dialect.SQLITE) == "paged"
    assert len(calls) == 1


# derived: Task 3 Step 1 (every frozen-set code survives RuntimeJournal read masking under MASKED and FULL)
@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.FULL])
def test_row_limits_survives_read_masking_under_masked_and_full(exposure: Exposure) -> None:
    _, handle, engine = _install(expose_values=exposure.value)
    with engine.begin() as conn:
        conn.execute(sa.text("create table owner (id integer primary key)"))
        conn.execute(sa.text("select id from owner where id > :id limit 10"), {"id": 0})

    captured_journal = handle.context.capture.journal
    assert captured_journal is not None
    captured_select = next(r for r in captured_journal.records("sql") if str(r["sql"]).startswith("select"))
    assert captured_select.get("rowLimits") == "paged"

    journal = RuntimeJournal(sources=("sql",), masker=Masker(exposure, True))
    expected = [*sorted(ROW_LIMIT_NON_NULL_VALUES), None]
    for index, code in enumerate(expected):
        journal.offer(
            {
                "source": "sql",
                "sql": "select ?",
                "requestId": f"r-{index}",
                "provenance": "EXECUTION",
                "failed": False,
                "rowLimits": code,
            }
        )

    records = journal.records("sql")
    assert [r.get("rowLimits") for r in records] == expected


# derived: Task 3 Step 2 (verdict computed inside _offer_to_journal guard so failures never hit SQL hook)
def test_raising_row_limits_still_records_trace_row_and_logs_sql_journal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, handle, engine = _install()
    recorder = handle.context.capture.sql_trace
    assert recorder is not None

    def boom(*_args: object, **_kwargs: object) -> str | None:
        raise RuntimeError("row limits bug")

    monkeypatch.setattr(recorder, "row_limits", boom)
    with caplog.at_level("WARNING", logger="sharpit"), engine.connect() as conn:
        conn.execute(sa.text("select 1 limit 1"))

    assert len(recorder.rows()) == 1
    assert "sql statement" not in caplog.text
    assert "sql journal" in caplog.text


# derived: scenario S3 (no output surface exposes rowLimits key or any member of the frozen set)
def test_row_limits_key_reaches_no_output_surface() -> None:
    app, handle, engine = _install(mcp_enabled="ON", cli_enabled=True)
    with engine.begin() as conn:
        conn.execute(sa.text("create table items (id integer primary key, label text)"))
        conn.execute(sa.text("insert into items (id, label) values (1, 'a'), (2, 'b')"))

    @app.get("/api/items")
    def list_items() -> dict[str, int]:
        with engine.connect() as conn:
            for index in range(5):
                conn.execute(sa.text("select id, label from items where id > :n limit 10"), {"n": index - 5})
        return {"ok": 1}

    client = TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False)
    for _ in range(3):
        assert client.get("/api/items").status_code == 200

    journal = handle.context.capture.journal
    assert journal is not None
    sql_events = [r for r in journal.records("sql") if r.get("requestId") is not None]
    assert len(sql_events) == 15
    assert sql_events[0].get("rowLimits") == "paged"

    request_id = str(sql_events[0]["requestId"])
    bodies: list[tuple[str, object]] = []

    for path in (
        "/sharpit/api/activity",
        "/sharpit/api/activity/journal",
        f"/sharpit/api/activity/request/{request_id}",
        f"/sharpit/api/activity/request/{request_id}/journal",
        "/sharpit/api/sql-trace",
        "/sharpit/api/runtime-insights",
    ):
        response = client.get(path)
        assert response.status_code == 200
        bodies.append((path, response.json()))

    insights_report = client.get("/sharpit/api/runtime-insights").json()
    assert len(insights_report["observations"]) >= 1
    for obs in insights_report["observations"]:
        detail_resp = client.get(f"/sharpit/api/runtime-insights/insights/{obs['id']}")
        assert detail_resp.status_code == 200
        bodies.append((f"insight:{obs['id']}", detail_resp.json()))

    mcp_list = client.post(
        "/sharpit/api/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_runtime_insights", "arguments": {"query": "all", "limit": 20}},
        },
    )
    assert mcp_list.status_code == 200
    mcp_list_json = mcp_list.json()
    bodies.append(("mcp:get_runtime_insights", mcp_list_json))
    for obs in mcp_list_json["result"]["structuredContent"]["observations"]:
        mcp_detail = client.post(
            "/sharpit/api/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_runtime_insight", "arguments": {"id": obs["id"]}},
            },
        )
        assert mcp_detail.status_code == 200
        bodies.append((f"mcp:get_runtime_insight:{obs['id']}", mcp_detail.json()))

    cli_list = client.post("/sharpit/api/cli/tools/get_runtime_insights", json={"query": "all", "limit": 20})
    assert cli_list.status_code == 200
    cli_list_json = cli_list.json()
    bodies.append(("cli:get_runtime_insights", cli_list_json))
    for obs in cli_list_json["observations"]:
        cli_detail = client.post("/sharpit/api/cli/tools/get_runtime_insight", json={"id": obs["id"]})
        assert cli_detail.status_code == 200
        bodies.append((f"cli:get_runtime_insight:{obs['id']}", cli_detail.json()))

    for surface, payload in bodies:
        keys: set[str] = set()
        strings: set[str] = set()
        _walk_json(payload, keys, strings)
        assert "rowLimits" not in keys, surface
        assert strings.isdisjoint(ROW_LIMIT_NON_NULL_VALUES), surface
