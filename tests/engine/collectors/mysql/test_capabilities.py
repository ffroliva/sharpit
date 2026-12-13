"""Capability states preserve unavailable and incomplete instrumentation evidence."""

from __future__ import annotations

from tests.engine.collectors.mysql.fakes import FakeMySqlConnection

from sharpit.engine.collectors.mysql.sections import DataSourceData, collect_capabilities


def test_capability_probe_reports_each_source_collection_and_timing_state() -> None:
    # ported: MySqlInstrumentationTests.unavailableTableInstrumentationNeverLooksLikeZeroActivityOrLatency
    conn = (
        FakeMySqlConnection()
        .with_rows(
            "CAPABILITIES",
            {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 1},
        )
        .with_rows(
            "CONSUMERS",
            {"name": "global_instrumentation", "enabled": "YES"},
            {"name": "statements_digest", "enabled": "YES"},
            {"name": "thread_instrumentation", "enabled": "NO"},
        )
        .with_rows(
            "INSTRUMENTS",
            {"category": "statement", "instruments": 2, "enabled": 2, "timed": 1},
            {"category": "table", "instruments": 1, "enabled": 1, "timed": 0},
            {"category": "metadata-lock", "instruments": 1, "enabled": 0, "timed": 0},
        )
    )
    data = DataSourceData("primary")

    collect_capabilities(conn, data)

    source_states = data.capabilities.get("sourceStates")
    assert source_states is not None
    assert source_states["statement-digest"]["collection"] == "ENABLED"
    assert source_states["statement-digest"]["timing"] == "UNKNOWN"
    assert source_states["table-io"]["collection"] == "ENABLED"
    assert source_states["table-io"]["timing"] == "DISABLED"
    assert source_states["metadata-locks"]["collection"] == "DISABLED"

    denied = FakeMySqlConnection().with_rows(
        "CAPABILITIES",
        {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 1},
    )
    denied.fail("CONSUMERS", "Access denied for performance_schema.setup_consumers")
    denied_data = DataSourceData("primary")
    collect_capabilities(denied, denied_data)
    assert denied_data.capabilities.get("sourceStates")["statement-digest"]["readability"] == "DENIED"
    assert denied_data.capabilities.get("sourceStates")["statement-digest"]["collection"] == "UNKNOWN"

    disabled = FakeMySqlConnection().with_rows(
        "CAPABILITIES",
        {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 0},
    )
    disabled_data = DataSourceData("primary")
    collect_capabilities(disabled, disabled_data)
    assert disabled_data.capabilities.get("sourceStates")["table-io"]["collection"] == "DISABLED"
    assert "tableIoRows" not in disabled_data.capabilities


def test_object_instrumentation_prefers_exact_then_schema_then_global_and_keeps_unknown() -> None:
    # ported: MySqlObjectInstrumentationTests.missingRulesDisableCollectionButUnreadOrTruncatedRulesRemainUnknown
    conn = (
        FakeMySqlConnection()
        .with_rows(
            "CAPABILITIES",
            {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 1},
        )
        .with_rows(
            "DATABASE",
            {"current_database": "shop"},
        )
        .with_rows(
            "OBJECTS",
            {"schema_name": "%", "object_name": "%", "enabled": "YES", "timed": "YES"},
            {"schema_name": "%", "object_name": "global_specific", "enabled": "NO", "timed": "NO"},
            {"schema_name": "shop", "object_name": "%", "enabled": "YES", "timed": "NO"},
            {"schema_name": "shop", "object_name": "orders", "enabled": "NO", "timed": "YES"},
            {"schema_name": "shop", "object_name": "literal%", "enabled": "NO", "timed": "NO"},
        )
    )
    data = DataSourceData("primary")
    collect_capabilities(conn, data)
    instrumentation = getattr(data, "object_instrumentation", None)
    assert instrumentation is not None
    assert instrumentation.for_object("orders") == ("DISABLED", "DISABLED")
    assert instrumentation.for_object("other") == ("ENABLED", "DISABLED")
    assert instrumentation.for_object("Orders") == ("ENABLED", "DISABLED")
    assert instrumentation.for_object("literal_suffix") == ("ENABLED", "DISABLED")
    assert instrumentation.for_object("literal%") == ("DISABLED", "DISABLED")

    limited = FakeMySqlConnection().with_rows(
        "CAPABILITIES",
        {"version": "8.4.0", "version_comment": "MySQL Community Server", "performance_schema": 1},
    )
    limited.with_rows("DATABASE", {"current_database": "shop"})
    limited.with_rows(
        "OBJECTS",
        *(
            {"schema_name": "shop", "object_name": f"table_{index}", "enabled": "YES", "timed": "YES"}
            for index in range(1025)
        ),
    )
    limited_data = DataSourceData("primary")
    collect_capabilities(limited, limited_data)
    limited_instrumentation = getattr(limited_data, "object_instrumentation", None)
    assert limited_instrumentation is not None
    assert limited_instrumentation.for_object("table_0") == ("ENABLED", "ENABLED")
    assert limited_instrumentation.for_object("missing") == ("UNKNOWN", "UNKNOWN")
