"""End-to-end SQL-text security sinks over FastAPI, SQLAlchemy, and sqlite3 (L3.10 Part A)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.conftest import SideEffectGuard

from fastapi import BackgroundTasks, FastAPI
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.capture.correlation import INTERNAL

sa = pytest.importorskip("sqlalchemy")

pytestmark = pytest.mark.needs_sqlalchemy

LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api"
SEEN_ONCE = " Seen in one request so far."
RAW_NAME = "alice-smith"  # the raw sqlite3 routes run this constant, never the query value


def _setup(
    tmp_path: Path,
    *,
    attach_engine: bool = True,
    **options: Any,
) -> tuple[FastAPI, Any, Any]:
    sqla.detach_all()
    engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=sa.pool.StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, active INTEGER,"
                " status TEXT, created_at TEXT, updated_at TEXT)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO users (id, name, active, status, created_at, updated_at)"
                " VALUES (1, 'alice', 1, 'open', '2026-01-01', '2026-01-02')"
            )
        )
    app = FastAPI()
    install_kwargs: dict[str, Any] = {
        "enabled": "ON",
        "show_banner": False,
        "config_scan": False,
        "state_dir": str(tmp_path / "state"),
        "agent_sensors": ("processes", "files", "security-sinks"),
        "agent_security_sinks_request_values": True,
    }
    if attach_engine:
        install_kwargs["engines"] = [engine]
    install_kwargs.update(options)
    handle = install(app, **install_kwargs)
    return app, engine, handle


def _client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url="http://localhost", client=LOCAL)


def _sensor(client: TestClient, handle: Any = None) -> dict[str, Any]:
    if handle is not None and (se := handle.context.capture.side_effects) is not None and se.store.pending is not None:
        se.store.pending._last_read = 0
    return client.get(f"{API}/side-effects/sensor?sensor=security-sinks").json()


# ported: SecuritySinksServiceTests.aConcatenatedStatementIsARowWithItsRedactedTextAndAParameterizedOneIsNone
def test_a_concatenated_statement_is_a_row_with_its_redacted_text_and_a_parameterized_one_is_none(
    tmp_path: Path, recorded_audit_hook: object
) -> None:
    del recorded_audit_hook
    app, _engine, handle = _setup(tmp_path)

    @app.get("/search")
    def search(name: str) -> str:
        with _engine.connect() as conn:
            conn.execute(sa.text(f"SELECT * FROM users WHERE name = '{name}' AND active = 1"))
            conn.execute(sa.text("SELECT * FROM users WHERE name = :n"), {"n": name})
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/search?name=alice-smith").status_code == 200
            report = _sensor(client)
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    assert report["sensor"]["state"] == "recording"
    rows = report["rows"]
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "SQL text"
    assert row["target"] == "SELECT * FROM users WHERE name = '{name}' AND active = ?"
    assert row["location"] == "inside a literal"
    assert row["parameter"] == "name"
    assert row["attribution"] == "GET /search"
    assert row["detail"].startswith(
        "Request input reached this SQL text unchanged: the value of `name` appeared inside a literal. "
        "Check that it is bound as a parameter or escaped."
    )
    assert row["detail"].endswith(SEEN_ONCE)
    assert "vulnerab" not in row["detail"].lower()
    assert "injection" not in row["detail"].lower()
    assert row["totalMillis"] == 0


# ported: SecuritySinksServiceTests.aSecondRequestWithAnotherValueConfirmsTheRow
def test_a_second_request_with_another_value_confirms_the_row(tmp_path: Path, recorded_audit_hook: object) -> None:
    del recorded_audit_hook
    app, engine, handle = _setup(tmp_path)

    @app.get("/search")
    def search(name: str) -> str:
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT * FROM users WHERE name = '{name}'"))
        return "ok"

    try:
        with _client(app) as client:
            r1 = client.get("/search?name=alice-smith").headers.get("X-Sharpit-Request-Id")
            r2 = client.get("/search?name=bob-jones").headers.get("X-Sharpit-Request-Id")
            rows = _sensor(client)["rows"]
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    assert len(rows) == 1
    row = rows[0]
    assert row["count"] == 2
    assert SEEN_ONCE not in row["detail"]
    if r1 and r2:
        assert set(row["exemplarRequestIds"]) == {r1, r2}


# ported: SecuritySinksServiceTests.aMatchOutsideALiteralWaitsForConfirmationAndOneThatNeverVariesIsNotShown
def test_a_match_outside_a_literal_waits_for_confirmation_and_one_that_never_varies_is_not_shown(
    tmp_path: Path, recorded_audit_hook: object
) -> None:
    del recorded_audit_hook
    app, engine, handle = _setup(tmp_path)

    @app.get("/orders")
    def orders(fields: str = "", sort: str = "") -> str:
        with engine.connect() as conn:
            if fields:
                conn.execute(sa.text("SELECT status FROM users WHERE id = 1"))
            if sort in ("created_at", "updated_at"):
                conn.execute(sa.text(f"SELECT * FROM users ORDER BY {sort}"))
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/orders?fields=status").status_code == 200
            assert client.get("/orders?fields=status").status_code == 200
            assert client.get("/orders?sort=created_at").status_code == 200
            assert _sensor(client, handle)["rows"] == []
            assert client.get("/orders?sort=updated_at").status_code == 200
            report = _sensor(client, handle)
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    rows = report["rows"]
    assert len(rows) == 1
    assert rows[0]["target"] == "SELECT * FROM users ORDER BY {sort}"
    assert rows[0]["location"] == "outside a literal"
    assert "outside a literal" in rows[0]["detail"]
    assert SEEN_ONCE not in rows[0]["detail"]
    assert any(
        line.startswith("1 security-sinks match is not shown yet: a value outside an SQL literal")
        for line in report["limitations"]
    )


# ported: SecuritySinksServiceTests.aValueInsideAnotherValuesSpanIsNeverShownFromOneRequestNorSaidToBeInsideALiteral
def test_a_value_inside_another_values_span_is_never_shown_from_one_request_nor_said_to_be_inside_a_literal(
    tmp_path: Path, recorded_audit_hook: object
) -> None:
    del recorded_audit_hook
    app, engine, handle = _setup(tmp_path)

    @app.get("/orders")
    def orders(sort: str, field: str) -> str:
        del field
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT * FROM users ORDER BY {sort}"))
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/orders?sort=status&field=stat").status_code == 200
            report = _sensor(client)
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    assert report["rows"] == []
    assert any(
        line.startswith("2 security-sinks matches are not shown yet: a value outside an SQL literal")
        for line in report["limitations"]
    )


# ported: SecuritySinksServiceTests.aDigitsOnlyValueInsideALiteralAlsoWaitsForConfirmation
def test_a_digits_only_value_inside_a_literal_also_waits_for_confirmation(
    tmp_path: Path, recorded_audit_hook: object
) -> None:
    del recorded_audit_hook
    app, engine, handle = _setup(tmp_path)

    @app.get("/item")
    def item(id: str) -> str:  # noqa: A002
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT * FROM users WHERE id = {id}"))
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/item?id=4242").status_code == 200
            assert _sensor(client, handle)["rows"] == []
            assert client.get("/item?id=4343").status_code == 200
            rows = _sensor(client, handle)["rows"]
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    assert len(rows) == 1
    assert rows[0]["target"] == "SELECT * FROM users WHERE id = {id}"
    assert rows[0]["location"] == "inside a literal"


# ported: SecuritySinksServiceTests.aStatementWithMoreMatchesThanCanBeRedactedKeepsNoText
def test_a_statement_with_more_matches_than_can_be_redacted_keeps_no_text(
    tmp_path: Path, recorded_audit_hook: object
) -> None:
    del recorded_audit_hook
    app, engine, handle = _setup(tmp_path)

    @app.get("/many")
    def many(name: str) -> str:
        clauses = " OR ".join(f"name = '{name}'" for _ in range(9))
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT * FROM users WHERE {clauses}"))
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/many?name=alice-smith").status_code == 200
            report = _sensor(client)
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    rows = report["rows"]
    assert len(rows) == 1
    assert rows[0]["target"] == "(text not kept)"
    assert "alice-smith" not in json.dumps(report)
    assert any(line.startswith("Request-value matching: ") for line in report["limitations"])


def test_paused_sql_trace_still_checks_sql_sinks_and_leaves_trace_empty(
    tmp_path: Path, recorded_audit_hook: object
) -> None:
    del recorded_audit_hook
    app, engine, handle = _setup(tmp_path)

    @app.get("/search")
    def search(name: str) -> str:
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT * FROM users WHERE name = '{name}'"))
        return "ok"

    try:
        handle.context.capture.sql_trace.set_recording(False)
        with _client(app) as client:
            assert client.get("/search?name=alice-smith").status_code == 200
            trace_rows = client.get(f"{API}/sql-trace").json()["entries"]
            sink_rows = _sensor(client)["rows"]
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    assert trace_rows == []
    assert len(sink_rows) == 1
    assert sink_rows[0]["kind"] == "SQL text"
    assert sink_rows[0]["target"] == "SELECT * FROM users WHERE name = '{name}'"


def test_raw_sqlite3_checked_only_when_sqlite3_trace_enabled(tmp_path: Path, recorded_audit_hook: object) -> None:
    del recorded_audit_hook
    app_on, _, handle_on = _setup(tmp_path / "on", attach_engine=False, sql_trace_sqlite3_enabled=True)
    app_off, _, handle_off = _setup(tmp_path / "off", attach_engine=False, sql_trace_sqlite3_enabled=False)

    @app_on.get("/raw")
    def raw_on(name: str) -> str:
        assert name == RAW_NAME
        with sqlite3.connect(":memory:") as conn:
            conn.execute(f"SELECT '{RAW_NAME}'")
        return "ok"

    @app_off.get("/raw")
    def raw_off(name: str) -> str:
        assert name == RAW_NAME
        with sqlite3.connect(":memory:") as conn:
            conn.execute(f"SELECT '{RAW_NAME}'")
        return "ok"

    try:
        with _client(app_on) as client_on:
            assert client_on.get(f"/raw?name={RAW_NAME}").status_code == 200
            rows_on = _sensor(client_on)["rows"]
        with _client(app_off) as client_off:
            assert client_off.get(f"/raw?name={RAW_NAME}").status_code == 200
            rows_off = _sensor(client_off)["rows"]
    finally:
        handle_on.uninstall_capture()
        handle_off.uninstall_capture()

    assert len(rows_on) == 1
    assert rows_on[0]["target"] == "SELECT '{name}'"
    assert rows_off == []


@pytest.mark.parametrize("exposure", ["METADATA_ONLY", "FULL"])
def test_metadata_only_and_full_exposures_keep_masked_sql_target_and_mask_code_secrets(
    tmp_path: Path, recorded_audit_hook: object, exposure: str
) -> None:
    del recorded_audit_hook
    bearer = "Bearer " + "_".join(("ghp", "1234567890abcdefghijklmnop"))
    app, engine, handle = _setup(tmp_path, expose_values=exposure, mask_secrets=False)

    @app.get("/secret-sql")
    def secret_sql(name: str) -> str:
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT '{name}' AS x -- auth {bearer}\n"))
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/secret-sql?name=alice-smith").status_code == 200
            report = _sensor(client)
        journal_rows = handle.context.capture.journal.records("security-sinks")
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    assert len(report["rows"]) == 1
    assert report["rows"][0]["target"] == "SELECT '{name}' AS x"
    assert report["rows"][0]["location"] == "inside a literal"
    assert len(journal_rows) == 1
    if exposure == "FULL":
        assert journal_rows[0]["target"] == "SELECT '{name}' AS x"
    else:
        assert journal_rows[0]["target"] is None


def test_internal_context_is_never_checked(tmp_path: Path, recorded_audit_hook: object) -> None:
    del recorded_audit_hook
    app, engine, handle = _setup(tmp_path)

    @app.get("/normal-sql")
    def normal_sql(name: str) -> str:
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT * FROM users WHERE name = '{name}'"))
        return "ok"

    @app.get("/internal-sql")
    def internal_sql(name: str) -> str:
        tok = INTERNAL.set(True)
        try:
            with engine.connect() as conn:
                conn.execute(sa.text(f"SELECT * FROM users WHERE name = '{name}'"))
        finally:
            INTERNAL.reset(tok)
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/normal-sql?name=normal-one").status_code == 200
            before = handle.context.capture.sensors.holder_status()
            assert client.get("/internal-sql?name=alice-smith").status_code == 200
            rows = _sensor(client)["rows"]
        status = handle.context.capture.sensors.holder_status()
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    assert before is not None
    assert before["checks"] == 1
    assert len(rows) == 1
    assert status is not None
    assert status["checks"] == 1


def test_a9_handed_off_work_while_open_is_checked_unowned_and_after_request_ends_is_not(
    tmp_path: Path, recorded_audit_hook: object
) -> None:
    del recorded_audit_hook
    app, engine, handle = _setup(tmp_path)
    release = threading.Event()
    done = threading.Event()
    workers: list[threading.Thread] = []

    async def detached_query(name: str) -> None:
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT * FROM users WHERE name = '{name}'"))

    def while_live_bg(name: str) -> None:
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT * FROM users WHERE name = '{name}'"))

    def after_response(name: str) -> None:
        release.wait(timeout=5)
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT * FROM users WHERE name = '{name}'"))
        done.set()

    @app.get("/open-task")
    async def open_task(name: str) -> str:
        task = asyncio.create_task(detached_query(name))
        await task
        return "ok"

    @app.get("/live-bg")
    def live_bg(name: str, tasks: BackgroundTasks) -> str:
        tasks.add_task(while_live_bg, name)
        return "ok"

    @app.get("/post-response")
    def post_response(name: str) -> str:
        thread = threading.Thread(target=after_response, args=(name,))
        workers.append(thread)
        thread.start()
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/open-task?name=alice-smith").status_code == 200
            status_after_open = handle.context.capture.sensors.holder_status()
            rows_after_open = _sensor(client, handle)["rows"]
            assert client.get("/live-bg?name=bob-jones").status_code == 200
            status_after_bg = handle.context.capture.sensors.holder_status()
            rows_after_bg = _sensor(client, handle)["rows"]
            assert client.get("/post-response?name=carol-white").status_code == 200
            release.set()
            assert done.wait(timeout=5)
            status_after_post = handle.context.capture.sensors.holder_status()
            rows_after_post = _sensor(client, handle)["rows"]
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=5)
        handle.uninstall_capture()
        sqla.detach_all()

    assert status_after_open is not None
    assert status_after_open["checks"] == 1
    assert rows_after_open == []
    assert status_after_bg is not None
    assert status_after_bg["checks"] == 2
    assert rows_after_bg == []
    assert status_after_post is not None
    assert status_after_post["checks"] == 2
    assert rows_after_post == []


def test_sql_over_16kb_and_reads_have_no_side_effects(
    tmp_path: Path, recorded_audit_hook: object, no_side_effects: SideEffectGuard
) -> None:
    import jinja2.environment  # noqa: F401 - the sensor watches it, so shutdown releases a monitoring tool id

    del recorded_audit_hook
    sqla.detach_all()
    engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=sa.pool.StaticPool,
    )
    app = FastAPI()
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        state_dir=str(no_side_effects.state_dir),
        agent_sensors=("processes", "files", "security-sinks"),
        agent_security_sinks_request_values=True,
    )

    @app.get("/long-before")
    def long_before(name: str) -> str:
        pad = "z" * 17_000
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT '{name}' WHERE '{pad}' = 'x'"))
        return "ok"

    @app.get("/long-after")
    def long_after(name: str) -> str:
        pad = "z" * 17_000
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT 1 WHERE '{pad}' = 'x' OR '{name}' = 'x'"))
        return "ok"

    no_side_effects.unblock_network()
    try:
        with _client(app) as client:
            assert client.get("/long-before?name=alice-smith").status_code == 200
            assert client.get("/long-after?name=bob-jones").status_code == 200
            no_side_effects.rebaseline()
            no_side_effects.block_network()
            report = _sensor(client)
            overview = client.get(f"{API}/side-effects").json()
            no_side_effects.finish()
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    assert len(report["rows"]) == 1
    assert report["rows"][0]["target"] == "(text not kept)"
    assert overview["available"] is True


# ported: SecuritySinksServiceTests.noSeededValueReachesAnyReportOrRowEvenAFourCharacterOne
def test_no_seeded_value_reaches_any_report_or_row_even_a_four_character_one(
    tmp_path: Path, recorded_audit_hook: object
) -> None:
    del recorded_audit_hook
    app, engine, handle = _setup(tmp_path)
    four = "".join(("ab", "cd"))
    name = "".join(("alice", "-smith"))

    @app.get("/both")
    def both(code: str, user: str) -> str:
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT '{code}' AS c, '{user}' AS u"))
        return "ok"

    try:
        with _client(app) as client:
            assert client.get(f"/both?code={four}&user={name}").status_code == 200
            side_effects = client.get(f"{API}/side-effects").json()
            sensor_report = _sensor(client)
            status = client.get(f"{API}/java-agent").json()
        journal_rows = handle.context.capture.journal.records("security-sinks")
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    assert len(sensor_report["rows"]) == 2
    dumped = json.dumps([side_effects, sensor_report, status, journal_rows])
    assert four not in dumped
    assert name not in dumped


def test_per_request_render_budget_drops_target_to_text_not_kept(tmp_path: Path, recorded_audit_hook: object) -> None:
    del recorded_audit_hook
    app, engine, handle = _setup(tmp_path)
    pad = "z" * 16_200

    @app.get("/many")
    def many(name: str) -> str:
        with engine.connect() as conn:
            for idx in range(5):
                stmt = f"SELECT id AS r{idx} FROM users WHERE name = '{name}' AND '{pad}' = 'z'"
                conn.execute(sa.text(stmt))
        return "ok"

    try:
        with _client(app) as client:
            assert client.get("/many?name=alice-smith").status_code == 200
            report = _sensor(client, handle)
    finally:
        handle.uninstall_capture()
        sqla.detach_all()

    rows = report["rows"]
    assert len(rows) == 5
    not_kept = [row for row in rows if row["target"] == "(text not kept)"]
    assert len(not_kept) == 1
    assert not_kept[0]["location"] == "inside a literal"


def _parameters_confirmed_by(tmp_path: Path, queries: list[str], *, is_async: bool) -> list[str]:
    """The parameters shown after one real request per query; a name used as an identifier shows only when confirmed."""
    app, engine, handle = _setup(tmp_path)

    def run(field: str, order: str) -> None:
        with engine.connect() as conn:
            conn.execute(sa.text(f"SELECT {field} FROM users ORDER BY {order}"))

    if is_async:

        @app.get("/list")
        async def list_async(field: str, order: str) -> str:
            await asyncio.sleep(0)
            run(field, order)
            return "ok"
    else:

        @app.get("/list")
        def list_sync(field: str, order: str) -> str:
            run(field, order)
            return "ok"

    try:
        with _client(app) as client:
            for query in queries:
                assert client.get(f"/list?{query}").status_code == 200
            report = _sensor(client, handle)
    finally:
        handle.uninstall_capture()
        sqla.detach_all()
    return sorted(row["parameter"] for row in report["rows"])


@pytest.mark.parametrize("is_async", [False, True])
def test_a_constant_parameter_is_not_confirmed_by_another_one_varying(
    tmp_path: Path, recorded_audit_hook: object, is_async: bool
) -> None:
    del recorded_audit_hook
    queries = ["field=name&order=status", "field=name&order=created_at"]
    assert _parameters_confirmed_by(tmp_path, queries, is_async=is_async) == ["order"]


@pytest.mark.parametrize("is_async", [False, True])
def test_every_parameter_that_varies_between_two_requests_is_confirmed(
    tmp_path: Path, recorded_audit_hook: object, is_async: bool
) -> None:
    del recorded_audit_hook
    queries = ["field=name&order=status", "field=active&order=created_at"]
    assert _parameters_confirmed_by(tmp_path, queries, is_async=is_async) == ["field", "order"]


def test_a_parameter_varying_after_many_requests_that_kept_it_is_still_confirmed(
    tmp_path: Path, recorded_audit_hook: object
) -> None:
    del recorded_audit_hook
    orders = ["status", "created_at", "updated_at", "active", "id+DESC"]
    queries = [f"field=name&order={order}" for order in orders] + ["field=active&order=status"]
    assert _parameters_confirmed_by(tmp_path, queries, is_async=False) == ["field", "order"]
