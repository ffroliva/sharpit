"""MySQL insight sections, collectors, masking and limits tests."""

from __future__ import annotations

from tests.engine.collectors.mysql.fakes import FakeMySqlConnection

from sharpit.engine.collectors.mysql.limits import RowLimits
from sharpit.engine.collectors.mysql.sections import (
    DataSourceData,
    collect_capabilities,
    collect_indexes,
    collect_metrics,
    collect_sessions,
    collect_statements,
    collect_tables,
)
from sharpit.engine.masking import Exposure, Masker

MASKED = Masker(Exposure.MASKED, True)


def test_statement_text_masked() -> None:
    # ported: MySqlValuesTests.statementTextMasked
    conn = FakeMySqlConnection().with_rows(
        "STATEMENTS",
        {
            "schema_name": "app",
            "digest": "d1",
            "digest_text": "SELECT * FROM tokens WHERE secret = 'super-secret-key-123'",
            "count_star": 5,
            "sum_timer_wait": 5000,
            "avg_timer_wait": 1000,
            "max_timer_wait": 2000,
            "sum_rows_affected": 0,
            "sum_rows_sent": 5,
            "sum_rows_examined": 5,
            "sum_no_index_used": 0,
        },
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)
    collect_statements(conn, MASKED, RowLimits(), data)
    assert len(data.statements) == 1
    assert "super-secret-key-123" not in data.statements[0]["digestText"]
    assert "SELECT" in data.statements[0]["digestText"]


def test_statements_match_v27_fields_and_choose_timing_or_call_count_order() -> None:
    # ported: MySqlCollectorsTests.globalDigestCollectionDoesNotDependOnThreadInstrumentation
    row = {
        "schema_name": "app",
        "digest": "digest-1",
        "digest_text": "SELECT * FROM orders WHERE id = ?",
        "calls": "12",
        "total_time": "10000000000",
        "average_time": "1000000000",
        "max_time": "2000000000",
        "rows_examined": "30",
        "rows_sent": "20",
        "errors": "2",
        "temporary_tables": "3",
        "temporary_disk_tables": "4",
    }
    timed = (
        FakeMySqlConnection()
        .with_rows(
            "CAPABILITIES",
            {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 1},
        )
        .with_rows("DATABASE", {"current_database": "app"})
        .with_rows(
            "CONSUMERS",
            {"name": "global_instrumentation", "enabled": "YES"},
            {"name": "statements_digest", "enabled": "YES"},
            {"name": "thread_instrumentation", "enabled": "NO"},
        )
        .with_rows(
            "INSTRUMENTS",
            {"category": "statement", "instruments": 1, "enabled": 1, "timed": 1},
        )
        .with_rows("STATEMENTS", row)
    )
    timed_data = DataSourceData("primary")
    collect_capabilities(timed, timed_data)
    section = collect_statements(timed, MASKED, RowLimits(max_statements=2), timed_data)
    assert timed_data.statements[0].get("schema") == "app"
    assert timed_data.statements[0].get("calls") == "12"
    assert timed_data.statements[0].get("totalTimeMs") == 10.0
    assert timed_data.statements[0].get("averageTimeMs") == 1.0
    assert timed_data.statements[0].get("maxTimeMs") == 2.0
    assert timed_data.statements[0].get("errors") == "2"
    assert timed_data.statements[0].get("temporaryTables") == "3"
    assert timed_data.statements[0].get("temporaryDiskTables") == "4"
    assert section["status"] == "AVAILABLE"
    timed_sql = next(sql for sql in timed.sql if "events_statements_summary_by_digest" in sql)
    assert "SUM_TIMER_WAIT DESC" in timed_sql
    assert timed.parameters[-2] == ("app", 3)

    untimed = FakeMySqlConnection().with_rows("STATEMENTS", row)
    untimed_data = DataSourceData("primary", database_name="app")
    untimed_data.capabilities = {
        "performanceSchema": True,
        "sourceStates": {"statement-digest": {"collection": "ENABLED", "timing": "DISABLED"}},
    }
    collect_statements(untimed, MASKED, RowLimits(), untimed_data)
    untimed_sql = next(sql for sql in untimed.sql if "events_statements_summary_by_digest" in sql)
    assert "COUNT_STAR DESC" in untimed_sql
    assert untimed_data.statements[0].get("totalTimeMs") is None
    assert untimed_data.statements[0].get("calls") == "12"


def test_statement_digest_text_stays_masked_and_server_overflow_is_not_schema_truncation() -> None:
    # ported: MySqlCollectorsTests.serverOverflowIsNotAttributedToSchemaAndDoesNotSetBootuiTruncation
    row = {
        "schema_name": "app",
        "digest": "digest-1",
        "digest_text": "SELECT * FROM users WHERE password = 'super-secret-key-123'",
        "calls": "1",
        "total_time": "1000000000",
        "average_time": "1000000000",
        "max_time": "1000000000",
        "rows_examined": "1",
        "rows_sent": "1",
        "errors": "0",
        "temporary_tables": "0",
        "temporary_disk_tables": "0",
    }
    conn = (
        FakeMySqlConnection().with_rows("STATEMENTS", row).with_rows("DIGEST_OVERFLOW", {"calls": "9007199254740993"})
    )
    data = DataSourceData("primary", database_name="app")
    data.capabilities = {
        "performanceSchema": True,
        "sourceStates": {"statement-digest": {"collection": "ENABLED", "timing": "ENABLED"}},
    }

    section = collect_statements(conn, MASKED, RowLimits(max_statements=1), data)

    assert "super-secret-key-123" not in data.statements[0].get("digestText", "")
    assert "server-wide" in (section.get("reason") or "")
    assert "separate from BootUI row caps" in (section.get("reason") or "")
    assert section["truncated"] is False
    assert data.truncated is False


def test_session_current_statement_masked() -> None:
    # ported: MySqlValuesTests.sessionCurrentStatementMasked
    conn = FakeMySqlConnection().with_rows(
        "SESSIONS",
        {
            "id": 42,
            "user": "root",
            "host": "localhost",
            "db": "app",
            "command": "Query",
            "time": 2,
            "state": "executing",
            "info": "SELECT * FROM users WHERE password='x'",
            "current_statement": "SELECT * FROM users WHERE password='x'",
        },
    )
    data = DataSourceData("primary")
    collect_sessions(conn, MASKED, RowLimits(), data)
    assert len(data.sessions) == 1
    assert "password='x'" not in data.sessions[0]["info"]
    assert data.sessions[0]["id"] == 42


def test_row_limits_truncate_and_flag() -> None:
    # ported: MySqlRowLimitsTests.rowLimitsTruncateAndFlag
    conn = FakeMySqlConnection().with_rows(
        "TABLES",
        {
            "table_schema": "app",
            "table_name": "orders",
            "table_type": "BASE TABLE",
            "engine": "InnoDB",
            "table_rows": 10,
            "avg_row_length": 10,
            "data_length": 100,
            "index_length": 100,
            "data_free": 0,
        },
        {
            "table_schema": "app",
            "table_name": "items",
            "table_type": "BASE TABLE",
            "engine": "InnoDB",
            "table_rows": 20,
            "avg_row_length": 10,
            "data_length": 200,
            "index_length": 200,
            "data_free": 0,
        },
        {
            "table_schema": "app",
            "table_name": "customers",
            "table_type": "BASE TABLE",
            "engine": "InnoDB",
            "table_rows": 30,
            "avg_row_length": 10,
            "data_length": 300,
            "index_length": 300,
            "data_free": 0,
        },
    )
    data = DataSourceData("primary")
    section = collect_tables(conn, RowLimits(max_tables=2), data)
    assert section["status"] == "AVAILABLE"
    assert section["rowCount"] == 2
    assert section["truncated"] is True
    assert len(data.tables) == 2


def test_mariadb_capabilities_differ() -> None:
    # ported: MySqlMariaDbTests.mariaDbCapabilitiesDiffer
    maria_conn = FakeMySqlConnection(dialect="mariadb", version=(10, 6, 12)).with_rows(
        "CAPABILITIES",
        {"version": "10.6.12-MariaDB", "version_comment": "mariadb.org binary distribution", "performance_schema": 1},
    )
    maria_data = DataSourceData("primary")
    collect_capabilities(maria_conn, maria_data)
    assert maria_data.capabilities["isMariaDb"] is True
    assert "10.6.12" in maria_data.capabilities["serverVersion"]

    mysql_conn = FakeMySqlConnection(dialect="mysql", version=(8, 4, 0)).with_rows(
        "CAPABILITIES",
        {"version": "8.4.0", "version_comment": "MySQL Community Server - GPL", "performance_schema": 1},
    )
    mysql_data = DataSourceData("primary")
    collect_capabilities(mysql_conn, mysql_data)
    assert mysql_data.capabilities["isMariaDb"] is False


def test_performance_schema_off_is_a_diagnostic() -> None:
    # ported: MySqlValuesTests.performanceSchemaOffIsADiagnostic
    conn = FakeMySqlConnection().with_rows(
        "CAPABILITIES",
        {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 0},
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)
    assert data.capabilities["performanceSchema"] is False
    assert len(data.diagnostics) >= 1
    assert any("performance_schema" in d["message"].lower() for d in data.diagnostics)


def test_indexes_include_handler_counters_and_timing_only_when_instrumented() -> None:
    # ported: MySqlInstrumentationTests.unavailableTableInstrumentationNeverLooksLikeZeroActivityOrLatency
    conn = (
        FakeMySqlConnection()
        .with_rows(
            "CAPABILITIES",
            {
                "version": "8.4.0",
                "version_comment": "MySQL Community Server",
                "performance_schema": 1,
                "lower_case_table_names": 2,
            },
        )
        .with_rows("DATABASE", {"current_database": "app"})
        .with_rows(
            "CONSUMERS",
            {"name": "global_instrumentation", "enabled": "YES"},
            {"name": "statements_digest", "enabled": "YES"},
        )
        .with_rows(
            "INSTRUMENTS",
            {"category": "table", "instruments": 1, "enabled": 1, "timed": 0},
        )
        .with_rows(
            "OBJECTS",
            {"schema_name": "app", "object_name": "orders", "enabled": "YES", "timed": "YES"},
        )
        .with_rows(
            "INDEX_USAGE",
            {
                "table_schema": "app",
                "table_name": "Orders",
                "index_name": "PRIMARY",
                "read_ops": "18446744073709551615",
                "write_ops": "2",
                "fetches": "3",
                "inserts": "4",
                "updates": "5",
                "deletes": "6",
                "time": "1000000000",
            },
        )
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)

    section = collect_indexes(conn, RowLimits(), data, MASKED)

    assert section["status"] == "AVAILABLE"
    assert data.indexes[0]["tableName"] == "Orders"
    assert data.indexes[0].get("readOperations") == "18446744073709551615"
    assert data.indexes[0].get("writeOperations") == "2"
    assert data.indexes[0].get("fetchOperations") == "3"
    assert data.indexes[0].get("insertOperations") == "4"
    assert data.indexes[0].get("updateOperations") == "5"
    assert data.indexes[0].get("deleteOperations") == "6"
    assert data.indexes[0].get("totalTimeMs") is None

    disabled = DataSourceData("primary", database_name="app")
    disabled.capabilities = {
        "performanceSchema": True,
        "sourceStates": {"table-io": {"collection": "DISABLED", "timing": "DISABLED"}},
    }
    disabled_conn = FakeMySqlConnection().with_rows("INDEX_USAGE", conn.rows["INDEX_USAGE"][0])
    collect_indexes(disabled_conn, RowLimits(), disabled, MASKED)
    assert disabled.indexes[0].get("readOperations") is None
    assert disabled.indexes[0].get("totalTimeMs") is None


def test_index_usage_is_schema_scoped_bounded_and_keeps_catalog_identifiers() -> None:
    # ported: MySqlInstrumentationTests.serverNormalizedKeysJoinCatalogAndIoEvidenceUnderFoldedIdentifierMode
    conn = FakeMySqlConnection().with_rows(
        "INDEX_USAGE",
        {"table_schema": "app", "table_name": "customers", "index_name": "idx_c"},
        {"table_schema": "other", "table_name": "ignored", "index_name": "idx_x"},
        {"table_schema": "app", "table_name": "orders", "index_name": "PRIMARY"},
        {"table_schema": "app", "table_name": "products", "index_name": "idx_p"},
    )
    data = DataSourceData("primary", database_name="app")
    data.capabilities = {
        "performanceSchema": True,
        "sourceStates": {"table-io": {"collection": "ENABLED", "timing": "UNKNOWN"}},
    }

    section = collect_indexes(conn, RowLimits(max_indexes=2), data, MASKED)

    assert [row["tableName"] for row in data.indexes] == ["customers", "orders"]
    assert section["truncated"] is True
    assert conn.parameters[-1] == ("app", 3)
    sql = conn.sql[-1]
    assert "WHERE OBJECT_SCHEMA=%s" in sql
    assert "ORDER BY OBJECT_NAME, INDEX_NAME" in sql
    assert "LIMIT %s" in sql


def test_vital_signs_keep_allow_list_labels_units_and_unsigned_counter_precision() -> None:
    # ported: MySqlCollectorsTests.metricLabelsExplainTheObservationWithoutChangingIdsValuesUnitsOrScopes
    names = (
        "Uptime",
        "Threads_connected",
        "Threads_running",
        "Max_used_connections",
        "Connections",
        "Aborted_connects",
        "Innodb_buffer_pool_reads",
        "Innodb_buffer_pool_read_requests",
        "Innodb_buffer_pool_pages_total",
        "Innodb_buffer_pool_pages_data",
        "Innodb_buffer_pool_pages_dirty",
        "Innodb_buffer_pool_pages_free",
        "Innodb_buffer_pool_wait_free",
        "Innodb_row_lock_current_waits",
        "Innodb_row_lock_waits",
        "Innodb_row_lock_time",
        "Innodb_log_waits",
    )
    conn = FakeMySqlConnection().with_rows(
        "STATUS_PFS",
        *({"name": name, "value": "9007199254740993" if name == "Connections" else "0"} for name in names[:-1]),
        {"name": "Threads_running", "value": "invalid"},
    )
    data = DataSourceData("primary")

    metrics = collect_metrics(conn, data, MASKED)

    assert {metric["id"] for metric in metrics} == set(names[:-1])
    by_id = {metric["id"]: metric for metric in metrics}
    assert by_id["Connections"]["value"] == "9007199254740993"
    assert by_id["Threads_running"]["value"] is None
    assert by_id["Connections"]["label"] == "Connection attempts"
    assert by_id["Uptime"]["label"] == "Server uptime"
    assert by_id["Uptime"]["unit"] == "seconds"
    assert by_id["Innodb_row_lock_time"]["unit"] == "milliseconds"
    assert by_id["Innodb_buffer_pool_pages_total"]["unit"] == "pages"
    assert by_id["Connections"]["scope"] == "SERVER"
    assert by_id["Connections"]["source"] == "global_status"
