"""MySQL insight sections, collectors, masking and limits tests."""

from __future__ import annotations

from datetime import datetime

from tests.engine.collectors.mysql.fakes import FakeMySqlConnection

from sharpit.engine.collectors.mysql.limits import ReadBudget, RowLimits
from sharpit.engine.collectors.mysql.sections import (
    DataSourceData,
    collect_all,
    collect_capabilities,
    collect_indexes,
    collect_lock_waits,
    collect_metrics,
    collect_replication,
    collect_sessions,
    collect_settings,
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
    assert "separate from sharpit row caps" in (section.get("reason") or "")
    assert section["truncated"] is False
    assert data.truncated is False


def test_session_user_host_masking_and_nullable_transaction_facts() -> None:
    # ported: MySqlCollectorsTests.noSelectedSchemaKeepsServerEvidenceAndSkipsOnlyAssociatedCollectors
    conn = FakeMySqlConnection().with_rows(
        "SESSIONS",
        {
            "thread_id": 42,
            "connection_id": 43,
            "user": "ghp_123456789012345678901234567890",
            "host": "mysql://app:secret@localhost",
            "db": "app",
            "command": "Query",
            "state_seconds": 2,
            "state": "executing",
        },
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)
    section = collect_sessions(conn, MASKED, RowLimits(), data)
    assert len(data.sessions) == 1
    assert "ghp_123456789012345678901234567890" not in str(data.sessions[0]["user"])
    assert "secret" not in str(data.sessions[0]["host"])
    assert data.sessions[0]["threadId"] == "42"
    assert data.sessions[0]["connectionId"] == "43"
    assert data.sessions[0]["transactionState"] is None
    assert data.sessions[0]["transactionAgeSeconds"] is None
    assert data.sessions[0]["rowsLocked"] is None
    assert data.sessions[0]["rowsModified"] is None
    assert section["reason"] is not None


def test_sessions_join_innodb_transactions_by_bounded_connection_ids() -> None:
    # ported: MySqlCollectorsTests.noSelectedSchemaKeepsServerEvidenceAndSkipsOnlyAssociatedCollectors
    capabilities = {
        "version": "8.4.0",
        "version_comment": "MySQL Community Server",
        "performance_schema": 1,
    }
    sessions = (
        {
            "thread_id": 500,
            "connection_id": 42,
            "user": "app",
            "host": "localhost",
            "db": "app",
            "command": "Query",
            "state": "executing",
            "state_seconds": "3.5",
        },
        {
            "thread_id": 501,
            "connection_id": 43,
            "user": "app",
            "host": "localhost",
            "db": "app",
            "command": "Sleep",
            "state": None,
            "state_seconds": "0",
        },
    )
    conn = (
        FakeMySqlConnection()
        .with_rows("CAPABILITIES", capabilities)
        .with_rows("DATABASE", {"current_database": "app", "connection_id": 999})
        .with_rows("SESSIONS", *sessions)
        .with_rows(
            "TRANSACTIONS",
            {
                "connection_id": 42,
                "state": "RUNNING",
                "age_seconds": "12.5",
                "rows_locked": "3",
                "rows_modified": "2",
            },
        )
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)

    section = collect_sessions(conn, MASKED, RowLimits(max_sessions=2), data)

    assert data.sessions[0].get("threadId") == "500"
    assert data.sessions[0].get("connectionId") == "42"
    assert data.sessions[0].get("transactionState") == "RUNNING"
    assert data.sessions[0].get("transactionAgeSeconds") == 12.5
    assert data.sessions[0].get("rowsLocked") == "3"
    assert data.sessions[0].get("rowsModified") == "2"
    assert data.sessions[1].get("transactionState") is None
    assert data.sessions[1].get("rowsLocked") is None
    assert section["reason"] is not None

    session_position = next(i for i, sql in enumerate(conn.sql) if "performance_schema.threads" in sql)
    transaction_position = next(i for i, sql in enumerate(conn.sql) if "information_schema.innodb_trx" in sql)
    assert conn.parameters[session_position] == ("app", "999", 3)
    assert conn.parameters[transaction_position] == ("42,43", 3)
    assert "PROCESSLIST_ID<>%s" in conn.sql[session_position]
    assert "FIND_IN_SET" in conn.sql[transaction_position]

    denied = (
        FakeMySqlConnection()
        .with_rows("CAPABILITIES", capabilities)
        .with_rows("DATABASE", {"current_database": "app", "connection_id": 999})
        .with_rows("SESSIONS", sessions[0])
        .fail("TRANSACTIONS", "Access denied for information_schema.innodb_trx")
    )
    denied_data = DataSourceData("primary")
    collect_capabilities(denied, denied_data)
    denied_section = collect_sessions(denied, MASKED, RowLimits(), denied_data)
    assert denied_data.sessions[0].get("transactionState") is None
    assert denied_data.sessions[0].get("transactionAgeSeconds") is None
    assert denied_data.sessions[0].get("rowsLocked") is None
    assert denied_data.sessions[0].get("rowsModified") is None
    assert denied_section["reason"] is not None


def test_no_selected_schema_skips_only_schema_associated_session_query() -> None:
    # ported: MySqlCollectorsTests.noSelectedSchemaKeepsServerEvidenceAndSkipsOnlyAssociatedCollectors
    conn = (
        FakeMySqlConnection()
        .with_rows(
            "CAPABILITIES",
            {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 1},
        )
        .with_rows("DATABASE", {"current_database": None, "connection_id": 999})
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)
    collect_metrics(conn, data, MASKED)

    section = collect_sessions(conn, MASKED, RowLimits(), data)

    assert section["status"] == "SKIPPED"
    assert data.metrics
    assert not any("performance_schema.threads" in sql for sql in conn.sql)
    assert not any("information_schema.innodb_trx" in sql for sql in conn.sql)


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
    data = DataSourceData("primary", database_name="app")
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


def test_innodb_section_contains_allow_listed_metrics_and_only_enabled_values() -> None:
    # ported: MySqlCollectorsTests.metricLabelsExplainTheObservationWithoutChangingIdsValuesUnitsOrScopes
    conn = FakeMySqlConnection().with_rows(
        "INNODB_METRICS",
        {"name": "lock_deadlocks", "value": "0", "status": "enabled"},
        {"name": "trx_rseg_history_len", "value": "42", "status": "disabled"},
    )
    data = collect_all(conn, MASKED, RowLimits(), ReadBudget.start(15.0), DataSourceData("primary"))
    metrics = {m["id"]: m for m in getattr(data, "innodb", [])}
    assert "Innodb_row_lock_time" in metrics
    assert metrics["Innodb_row_lock_time"]["value"] == "0"
    assert metrics["lock_deadlocks"]["value"] == "0"
    assert metrics["trx_rseg_history_len"]["value"] is None
    assert "WHERE NAME IN ('lock_deadlocks','trx_rseg_history_len')" in " ".join(conn.sql)
    section = next(s for s in data.sections if s["id"] == "innodb")
    assert section["reason"] is not None


def test_innodb_unsupported_enabled_state_stays_unknown() -> None:
    conn = FakeMySqlConnection().with_rows(
        "INNODB_METRICS",
        {"name": "lock_deadlocks", "value": "3", "status": "YES"},
        {"name": "trx_rseg_history_len", "value": "9", "status": "1"},
    )
    data = collect_all(conn, MASKED, RowLimits(), ReadBudget.start(15.0), DataSourceData("primary"))
    metrics = {m["id"]: m for m in getattr(data, "innodb", [])}
    assert metrics["lock_deadlocks"]["value"] is None
    assert "unknown enabled state" in str(next(s for s in data.sections if s["id"] == "innodb")["reason"])


def test_replication_merges_receiver_applier_coordinator_and_worker_evidence() -> None:
    # ported: MySqlCollectorsTests.coordinatorOnlyErrorsSurviveTheChannelProjection
    conn = (
        FakeMySqlConnection()
        .with_rows("REPLICATION_RECEIVER", {"channel": "fixture", "state": "ON", "error": "0"})
        .with_rows("REPLICATION_APPLIER", {"channel": "fixture", "state": "OFF"})
        .with_rows("REPLICATION_COORDINATOR", {"channel": "fixture", "error": "1756"})
        .with_rows("REPLICATION_WORKER", {"channel": "fixture", "workers": "4", "errors": "0", "error": "0"})
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)

    section = collect_replication(conn, RowLimits(), data, MASKED)

    channel = data.replication_channels[0]
    assert channel.get("channel") == "fixture"
    assert channel["receiverState"] == "ON"
    assert channel["applierState"] == "OFF"
    assert channel["workerCount"] == "4"
    assert channel["errorCount"] == "0"
    assert channel["lastErrorNumber"] == 1756
    assert section["status"] == "AVAILABLE"
    assert all("LIMIT %s" in sql for sql in conn.sql if "replication_" in sql)


def test_replication_error_time_from_the_driver_is_reported_as_text() -> None:
    # PyMySQL returns a datetime for LAST_ERROR_TIMESTAMP once a replica has a real error; the report is JSON.
    conn = FakeMySqlConnection().with_rows(
        "REPLICATION_RECEIVER",
        {"channel": "fixture", "state": "ON", "error": "1236", "last_error_timestamp": datetime(2026, 1, 2, 3, 4, 5)},
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)

    collect_replication(conn, RowLimits(), data, MASKED)

    assert data.replication_channels[0]["lastErrorTimestamp"] == "2026-01-02 03:04:05"


def test_mariadb_replication_keeps_receiver_unknown_and_empty_channels_complete() -> None:
    # ported: MySqlMariaDbTests.replicationChannelsOnMariaDbKeepReceiverStateUnknown
    conn = (
        FakeMySqlConnection("mariadb", (10, 11, 0))
        .with_rows("REPLICATION_APPLIER", {"channel": "", "state": "ON"})
        .with_rows("REPLICATION_COORDINATOR", {"channel": "", "error": "0"})
        .with_rows("REPLICATION_WORKER", {"channel": "", "workers": "1", "errors": "0", "error": "0"})
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)

    section = collect_replication(conn, RowLimits(), data, MASKED)

    assert len(data.replication_channels) == 1
    channel = data.replication_channels[0]
    assert channel.get("receiverState") is None
    assert channel.get("lastErrorNumber") is None
    assert "receiver (I/O thread)" in str(section["reason"])
    assert not any("replication_connection_status" in sql for sql in conn.sql)

    empty = FakeMySqlConnection("mariadb", (10, 11, 0))
    empty_data = DataSourceData("primary")
    collect_capabilities(empty, empty_data)
    empty_section = collect_replication(empty, RowLimits(), empty_data, MASKED)
    assert empty_section["status"] == "AVAILABLE"
    assert empty_section["reason"] is None


def test_settings_are_the_fixed_mysql_and_mariadb_allow_lists() -> None:
    mysql_names = (
        "max_connections",
        "innodb_buffer_pool_size",
        "innodb_flush_log_at_trx_commit",
        "sync_binlog",
        "log_bin",
        "read_only",
        "super_read_only",
        "transaction_isolation",
        "transaction_read_only",
        "innodb_lock_wait_timeout",
        "performance_schema",
        "performance_schema_digests_size",
        "performance_schema_max_digest_length",
        "max_digest_length",
        "information_schema_stats_expiry",
        "tmp_table_size",
        "sql_mode",
    )
    maria_names = tuple(
        name for name in mysql_names if name not in ("super_read_only", "information_schema_stats_expiry")
    )
    mysql_conn = FakeMySqlConnection().with_rows(
        "SETTINGS",
        *({"name": name, "value": "1"} for name in reversed(mysql_names) if name != "sql_mode"),
    )
    mysql_data = DataSourceData("mysql")

    collect_settings(mysql_conn, RowLimits(max_settings=40), mysql_data, MASKED)

    expected_mysql = tuple(name for name in mysql_names if name != "sql_mode")
    assert tuple(row["name"] for row in mysql_data.settings) == expected_mysql
    assert all(row["scope"] == "GLOBAL" for row in mysql_data.settings)
    assert all(row["source"] == "global-system-variables" for row in mysql_data.settings)
    mysql_sql = next(sql for sql in mysql_conn.sql if "@@global.max_connections" in sql)
    assert "SHOW GLOBAL VARIABLES" not in mysql_sql
    assert "LIMIT %s" in mysql_sql
    assert tuple(name for name in mysql_names if f"@@global.{name}" in mysql_sql) == mysql_names
    assert mysql_conn.parameters[mysql_conn.sql.index(mysql_sql)] == (40,)

    maria_conn = FakeMySqlConnection("mariadb", (10, 11, 0)).with_rows(
        "SETTINGS", *({"name": name, "value": "1"} for name in reversed(maria_names))
    )
    maria_data = DataSourceData("mariadb")

    collect_capabilities(maria_conn, maria_data)
    collect_settings(maria_conn, RowLimits(max_settings=15), maria_data, MASKED)

    assert tuple(row["name"] for row in maria_data.settings) == maria_names
    maria_sql = next(sql for sql in maria_conn.sql if "@@global.max_connections" in sql)
    assert "@@global.super_read_only" not in maria_sql
    assert "@@global.information_schema_stats_expiry" not in maria_sql


def test_tables_join_schema_scoped_io_counts_and_timing_with_catalog_estimates() -> None:
    # ported: MySqlInstrumentationTests.serverNormalizedKeysJoinCatalogAndIoEvidenceUnderFoldedIdentifierMode
    conn = (
        FakeMySqlConnection()
        .with_rows(
            "CAPABILITIES", {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 1}
        )
        .with_rows("DATABASE", {"current_database": "app"})
        .with_rows(
            "TABLES",
            {
                "table_schema": "app",
                "table_name": "orders",
                "instrumentation_name": "orders",
                "table_type": "BASE TABLE",
                "engine": "InnoDB",
                "table_rows": "5",
                "data_length": "256",
                "index_length": "128",
            },
        )
        .with_rows(
            "TABLE_IO",
            {
                "object_schema": "app",
                "table_name": "orders",
                "instrumentation_name": "orders",
                "read_ops": "9",
                "write_ops": "3",
                "time": "2500000000",
            },
        )
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)

    section = collect_tables(conn, RowLimits(max_tables=2), data)

    assert section["status"] == "AVAILABLE"
    assert data.tables[0]["tableRows"] == "5"
    assert data.tables[0]["dataLength"] == "256"
    assert data.tables[0].get("readOperations") == "9"
    assert data.tables[0].get("writeOperations") == "3"
    assert data.tables[0].get("totalTimeMs") == 2.5
    io_sql = next(sql for sql in conn.sql if "table_io_waits_summary_by_table" in sql)
    assert "WHERE OBJECT_SCHEMA=%s" in io_sql
    assert "ORDER BY OBJECT_NAME" in io_sql
    assert conn.parameters[conn.sql.index(io_sql)] == ("app", 3)


def test_table_io_rows_and_instrumentation_rules_are_bounded() -> None:
    conn = (
        FakeMySqlConnection()
        .with_rows(
            "CAPABILITIES", {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 1}
        )
        .with_rows("DATABASE", {"current_database": "app"})
        .with_rows(
            "TABLES",
            {
                "table_schema": "app",
                "table_name": "a",
                "instrumentation_name": "a",
                "table_type": "BASE TABLE",
                "engine": "InnoDB",
            },
            {
                "table_schema": "app",
                "table_name": "b",
                "instrumentation_name": "b",
                "table_type": "BASE TABLE",
                "engine": "InnoDB",
            },
        )
        .with_rows(
            "TABLE_IO",
            {
                "object_schema": "app",
                "table_name": "a",
                "instrumentation_name": "a",
                "read_ops": "0",
                "write_ops": "2",
                "time": "0",
            },
        )
        .with_rows("INSTRUMENTS", {"category": "table", "instruments": 1, "enabled": 1, "timed": 0})
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)

    section = collect_tables(conn, RowLimits(max_tables=1), data)

    assert len(data.tables) == 1
    assert section["truncated"] is True
    assert data.tables[0].get("readOperations") == "0"
    assert data.tables[0].get("writeOperations") == "2"
    assert data.tables[0].get("totalTimeMs") is None
    assert "LIMIT %s" in next(sql for sql in conn.sql if "table_io_waits_summary_by_table" in sql)


def test_metadata_lock_rows_are_schema_scoped_and_combined_lock_cap_is_shared() -> None:
    conn = (
        FakeMySqlConnection()
        .with_rows(
            "ROW_LOCKS",
            {
                "requesting_thread": "10",
                "blocking_thread": "20",
                "schema_name": "app",
                "object_name": "orders",
                "index_name": "PRIMARY",
                "requested_mode": "X",
                "blocking_mode": "S",
            },
        )
        .with_rows(
            "METADATA_LOCKS",
            {
                "requesting_thread": "11",
                "schema_name": "app",
                "object_name": "customers",
                "requested_mode": "EXCLUSIVE",
            },
            {"requesting_thread": "12", "schema_name": "app", "object_name": "invoices", "requested_mode": "SHARED"},
        )
    )
    data = DataSourceData("primary", database_name="app")
    data.capabilities = {
        "performanceSchema": True,
        "isMariaDb": False,
        "sourceStates": {"metadata-locks": {"collection": "ENABLED", "timing": "NOT_APPLICABLE"}},
    }

    section = collect_lock_waits(conn, MASKED, RowLimits(max_lock_waits=2), data)

    assert [row.get("kind") for row in data.lock_waits] == ["ROW", "METADATA"]
    assert data.lock_waits[0].get("schemaName") == "app"
    assert data.lock_waits[0].get("objectName") == "orders"
    assert data.lock_waits[0].get("blockingThreadId") == "20"
    assert data.lock_waits[1].get("requestingThreadId") == "11"
    assert data.lock_waits[1].get("blockingThreadId") is None
    assert section["truncated"] is True
    metadata_sql = next(sql for sql in conn.sql if "performance_schema.metadata_locks" in sql)
    assert "OBJECT_SCHEMA=%s" in metadata_sql
    assert "LOCK_STATUS='PENDING'" in metadata_sql
    assert conn.parameters[conn.sql.index(metadata_sql)] == ("app", 2)


def test_unavailable_metadata_instrumentation_preserves_sessions_and_row_locks() -> None:
    conn = (
        FakeMySqlConnection()
        .with_rows(
            "CAPABILITIES", {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 1}
        )
        .with_rows("DATABASE", {"current_database": "app", "connection_id": 999})
        .with_rows(
            "SESSIONS",
            {
                "thread_id": "10",
                "connection_id": "11",
                "user": "app",
                "host": "localhost",
                "db": "app",
                "command": "Query",
                "state": "executing",
            },
        )
        .with_rows(
            "ROW_LOCKS",
            {
                "requesting_thread": "10",
                "blocking_thread": "20",
                "schema_name": "app",
                "object_name": "orders",
                "requested_mode": "X",
                "blocking_mode": "S",
            },
        )
        .fail("INSTRUMENTS", "Access denied for setup_instruments")
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)
    collect_sessions(conn, MASKED, RowLimits(), data)

    section = collect_lock_waits(conn, MASKED, RowLimits(), data)

    assert len(data.sessions) == 1
    assert len(data.lock_waits) == 1
    assert data.lock_waits[0].get("kind") == "ROW"
    assert "unknown" in (section["reason"] or "").lower()
    assert not any("performance_schema.metadata_locks" in sql for sql in conn.sql)


def test_replication_channels_past_the_limit_are_reported_truncated() -> None:
    channels = [{"channel": f"c{index}", "state": "ON"} for index in range(3)]
    conn = FakeMySqlConnection()
    for kind in ("REPLICATION_RECEIVER", "REPLICATION_APPLIER", "REPLICATION_COORDINATOR", "REPLICATION_WORKER"):
        conn.with_rows(kind, *channels)
    data = DataSourceData("primary")
    collect_capabilities(conn, data)

    section = collect_replication(conn, RowLimits(max_replication_channels=2), data, MASKED)

    assert section["truncated"] is True
    assert data.truncated is True
    assert [channel["channel"] for channel in data.replication_channels] == ["c0", "c1"]


def test_settings_past_the_limit_are_reported_truncated() -> None:
    data = DataSourceData("primary")

    section = collect_settings(FakeMySqlConnection(), RowLimits(max_settings=3), data, MASKED)

    assert section["truncated"] is True
    assert section["reason"] is None
    assert data.truncated is True
    assert [setting["name"] for setting in data.settings] == [
        "max_connections",
        "innodb_buffer_pool_size",
        "innodb_flush_log_at_trx_commit",
    ]
