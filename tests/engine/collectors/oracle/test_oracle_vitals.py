"""The settings and the vital signs. ``ANSWERS`` starts from the rows of BootUI's
``FakeOracleServer``. The other rows are constructed for one rule each; no server answered here."""

from __future__ import annotations

from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, oracle_error, state

from sharpit.engine.collectors.oracle import sql_vitals as sql
from sharpit.engine.collectors.oracle import vitals
from sharpit.engine.collectors.oracle.common import State, data_source
from sharpit.engine.collectors.oracle.limits import RowLimits
from sharpit.engine.masking import Exposure, Masker

DENIED = oracle_error("ORA-00942")
TIMEOUT = oracle_error("DPY-4024")
PARAMETER = ("NAME", "VALUE", "ISDEFAULT", "ISMODIFIED", "ISPDB_MODIFIABLE")
NLS = ("NAME", "SESSION_VALUE", "DATABASE_VALUE")
INSTANCE = (
    "INSTANCE_NUMBER",
    "INSTANCE_NAME",
    "VERSION",
    "STARTUP_TIME_ISO",
    "STATUS",
    "PARALLEL",
    "DATABASE_STATUS",
    "EDITION",
)
CONTAINER = ("CON_ID", "NAME", "OPEN_MODE", "RESTRICTED", "OPEN_TIME_ISO", "TOTAL_SIZE")
LIMIT = (
    "RESOURCE_NAME",
    "CURRENT_UTILIZATION",
    "MAX_UTILIZATION",
    "INITIAL_ALLOCATION",
    "LIMIT_VALUE",
    "CON_ID",
)
SERVER_VIEWS = (
    "SYS.V_$INSTANCE",
    "SYS.V_$CONTAINERS",
    "SYS.V_$RESOURCE_LIMIT",
    "SYS.V_$CON_SYS_TIME_MODEL",
    "SYS.V_$CON_SYSSTAT",
    "SYS.V_$SGAINFO",
    "SYS.V_$PGASTAT",
)
ANSWERS: dict[str, Any] = {
    sql.PARAMETERS: (
        PARAMETER,
        [
            ("statistics_level", "TYPICAL", "TRUE", "FALSE", "TRUE"),
            ("open_cursors", "300", "TRUE", "FALSE", "TRUE"),
            ("cursor_sharing", "EXACT", "TRUE", "FALSE", "TRUE"),
        ],
    ),
    sql.NLS_PARAMETERS: (NLS, [("NLS_SORT", "BINARY", "BINARY")]),
    sql.INSTANCE_INFO: (
        INSTANCE,
        [(1, "FREE", "23.0.0.0.0", "2026-12-10T07:00:00", "OPEN", "NO", "ACTIVE", "FREE")],
    ),
    sql.CONTAINER_INFO: (CONTAINER, [(3, "FREEPDB1", "READ WRITE", "NO", "2026-12-10T07:01:00", 1073741824)]),
    sql.RESOURCE_LIMITS: (LIMIT, [("sessions", 18, 25, "400", "400", 0)]),
    sql.TIME_MODEL_CONTAINER: (("STAT_NAME", "VALUE"), [("DB time", 600000), ("DB CPU", 200000)]),
    sql.TIME_MODEL_INSTANCE: (("STAT_NAME", "VALUE"), [("DB time", 700000)]),
    sql.SYSSTAT_CONTAINER: (
        ("NAME", "VALUE"),
        [("session logical reads", 1000), ("parse count (total)", 200), ("redo size", 2**60 + 1)],
    ),
    sql.SYSSTAT_INSTANCE: (("NAME", "VALUE"), [("session logical reads", 2000)]),
    sql.SGA_INFO: (("NAME", "BYTES", "RESIZEABLE", "CON_ID"), [("Buffer Cache Size", 536870912, "Yes", 0)]),
    sql.PGA_STAT: (
        ("NAME", "VALUE", "UNIT", "CON_ID"),
        [("total PGA allocated", 134217728, "bytes", 0), ("cache hit percentage", 97, "percent", 0)],
    ),
    sql.SCHEMA_INVALID_OBJECTS: (("INVALID_COUNT",), [(0,)]),
}


def _collect(answers: dict[str, Any] | None = None, **options: Any) -> State:
    current = state(FakeOracleConnection(ANSWERS | (answers or {})), **options)
    vitals.collect(current)
    return current


def _parameters(*rows: tuple[str, str | None]) -> dict[str, Any]:
    return {sql.PARAMETERS: (PARAMETER, [(name, value, "TRUE", "FALSE", "TRUE") for name, value in rows])}


def _section(current: State, key: str) -> dict[str, Any]:
    return next(dict(section) for section in data_source(current)["sections"] if section["id"] == key)


def _signs(current: State) -> dict[str, tuple[str | None, str, str]]:
    return {sign["id"]: (sign["value"], sign["unit"], sign["source"]) for sign in current.vital_signs}


def _sent(current: State) -> list[str]:
    return [statement for statement, _binds in current.conn.sent]


# ported: OracleInsightServiceTests.collectsPrivilegedSectionsComputesDeltasAndRedactsStatementLiterals
def test_a_container_is_read_from_its_own_views() -> None:
    current = _collect()
    assert _signs(current) == {
        "container_total_bytes": ("1073741824", "bytes", "SYS.V_$CONTAINERS"),
        "sessions_current": ("18", "count", "SYS.V_$RESOURCE_LIMIT"),
        "sessions_limit": ("400", "count", "SYS.V_$RESOURCE_LIMIT"),
        "session logical reads": ("1000", "blocks", "SYS.V_$CON_SYSSTAT"),
        "parse count (total)": ("200", "count", "SYS.V_$CON_SYSSTAT"),
        "redo size": ("1152921504606846977", "bytes", "SYS.V_$CON_SYSSTAT"),
        "sga:Buffer Cache Size": ("536870912", "bytes", "SYS.V_$SGAINFO"),
        "pga:total PGA allocated": ("134217728", "bytes", "SYS.V_$PGASTAT"),
        "pga:cache hit percentage": ("97", "%", "SYS.V_$PGASTAT"),
        "schema_invalid_objects": ("0", "count", "SYS.ALL_OBJECTS"),
        "open_cursors_parameter": ("300", "count", "SYS.V_$PARAMETER"),
    }
    assert current.time_model[0] == {
        "id": "DB time",
        "label": "DB time",
        "value": "600000",
        "unit": "us",
        "scope": "CONTAINER",
        "source": "SYS.V_$CON_SYS_TIME_MODEL",
    }
    assert (current.startup_time, current.container_open_time) == ("2026-12-10T07:00:00", "2026-12-10T07:01:00")
    assert (current.instance_number, current.instance_name, current.rac_cluster) == ("1", "FREE", False)
    assert _section(current, "vital-signs")["reason"] is None


def test_the_labels_and_scopes_are_bootuis() -> None:
    signs = _collect().vital_signs
    assert {sign["id"]: (sign["label"], sign["scope"]) for sign in signs if ":" in sign["id"] or "_" in sign["id"]} == {
        "container_total_bytes": ("Container size", "CONTAINER"),
        "sessions_current": ("Sessions (current)", "INSTANCE"),
        "sessions_limit": ("Sessions (limit)", "INSTANCE"),
        "sga:Buffer Cache Size": ("SGA Buffer Cache Size", "INSTANCE"),
        "pga:total PGA allocated": ("PGA total PGA allocated", "INSTANCE"),
        "pga:cache hit percentage": ("PGA cache hit percentage", "INSTANCE"),
        "schema_invalid_objects": ("Invalid schema objects", "SELECTED_SCHEMA"),
        "open_cursors_parameter": ("open_cursors (per session limit)", "SESSION"),
    }


@pytest.mark.parametrize("con_id", ["0", None])
def test_a_database_without_containers_is_read_from_the_views_of_the_instance(con_id: str | None) -> None:
    current = _collect(context={"current_schema": "APP", "session_user": "APP", "con_id": con_id})
    assert _signs(current)["session logical reads"] == ("2000", "blocks", "SYS.V_$SYSSTAT")
    assert (current.time_model[0]["value"], current.time_model[0]["scope"]) == ("700000", "INSTANCE")
    assert not [statement for statement in _sent(current) if "V_$CON" in statement]


def test_an_unlimited_resource_is_shown_as_such() -> None:
    current = _collect({sql.RESOURCE_LIMITS: (LIMIT, [("processes", 5, 9, "300", " UNLIMITED", 0)])})
    assert _signs(current)["processes_limit"][0] == "UNLIMITED"


def test_the_value_of_the_whole_instance_wins_over_that_of_the_container() -> None:
    current = _collect({sql.SGA_INFO: (("NAME", "BYTES", "RESIZEABLE", "CON_ID"), [("X", 9, "", 0), ("X", 4, "", 3)])})
    assert [sign["value"] for sign in current.vital_signs if sign["id"] == "sga:X"] == ["9"]


def test_statistics_level_basic_gives_no_times() -> None:
    current = _collect(_parameters(("statistics_level", " basic ")))
    assert (current.time_model, current.statistics_level, current.micros("0")) == ([], "BASIC", None)
    assert sql.TIME_MODEL_CONTAINER not in _sent(current)
    assert _section(current, "vital-signs")["reason"] == (
        "STATISTICS_LEVEL is BASIC; DB time-model and segment timing statistics are disabled."
    )


@pytest.mark.parametrize(
    ("parameters", "zero", "more"),
    [
        ([("statistics_level", "TYPICAL")], "0", "7"),
        ([("statistics_level", "ALL"), ("timed_statistics", "TRUE")], "0", "7"),
        ([("statistics_level", "TYPICAL"), ("timed_statistics", "FALSE")], None, None),
        ([("timed_statistics", "FALSE")], None, None),
        ([("open_cursors", "300")], None, "7"),
    ],
)
def test_a_time_of_zero_is_shown_only_when_the_server_measures_times(
    parameters: list[tuple[str, str]], zero: str | None, more: str | None
) -> None:
    times = (("STAT_NAME", "VALUE"), [("DB time", 7), ("DB CPU", 0)])
    current = _collect(_parameters(*parameters) | {sql.TIME_MODEL_CONTAINER: times})
    assert [metric["value"] for metric in current.time_model] == [more, zero]


def test_untimed_statistics_are_named() -> None:
    current = _collect(_parameters(("statistics_level", "TYPICAL"), ("timed_statistics", "FALSE")))
    assert _section(current, "vital-signs")["reason"] == (
        "TIMED_STATISTICS is FALSE; the server does not measure times, so they are unknown."
    )


@pytest.mark.parametrize("value", [None, "", "scott/tiger@db"])
def test_a_statistics_level_that_oracle_does_not_know_stays_unknown(value: str | None) -> None:
    current = _collect(_parameters(("statistics_level", value)))
    assert (current.statistics_level, current.timed) == ("UNKNOWN", None)


def test_a_cluster_flag_that_was_not_read_is_unknown() -> None:
    row = (1, "FREE", "23.0.0.0.0", "2026-12-10T07:00:00", "OPEN", None, "ACTIVE", "FREE")
    assert _collect({sql.INSTANCE_INFO: (INSTANCE, [row])}).rac_cluster is None


def test_a_cluster_is_told() -> None:
    row = (2, "FREE2", "23.0.0.0.0", "2026-12-10T07:00:00", "OPEN", "YES", "ACTIVE", "FREE")
    current = _collect({sql.INSTANCE_INFO: (INSTANCE, [row])})
    assert (current.rac_cluster, current.instance_name) == (True, "FREE2")


def test_the_settings_of_the_server_and_the_session() -> None:
    changed = {sql.NLS_PARAMETERS: (NLS, [("NLS_SORT", "GERMAN", "BINARY"), ("NLS_COMP", "BINARY", "BINARY")])}
    assert [tuple(setting.values()) for setting in _collect(changed).settings[2:]] == [
        ("cursor_sharing", "EXACT", None, "SESSION", "SYS.V_$PARAMETER", False),
        ("NLS_SORT", "GERMAN", "BINARY", "SESSION", "SYS.NLS_SESSION_PARAMETERS", True),
        ("NLS_COMP", "BINARY", "BINARY", "SESSION", "SYS.NLS_SESSION_PARAMETERS", False),
    ]


@pytest.mark.parametrize(
    ("flag", "modified"), [("MODIFIED", True), ("SYSTEM_MOD", True), ("FALSE", False), (None, None)]
)
def test_a_modified_parameter(flag: str | None, modified: bool | None) -> None:
    rows = [("open_cursors", "300", "TRUE", flag, "TRUE")]
    assert _collect({sql.PARAMETERS: (PARAMETER, rows)}).settings[0]["modified"] is modified


def test_two_hidden_values_are_not_called_equal() -> None:
    dates = {sql.NLS_PARAMETERS: (NLS, [("NLS_DATE_FORMAT", "DD/MM/RR", "MM/DD/YYYY")])}
    setting = _collect(dates).settings[-1]
    assert (setting["value"], setting["databaseValue"], setting["modified"]) == ("******", "******", None)


def test_a_password_in_a_setting_is_hidden_in_full_exposure() -> None:
    secret = "tiger" + "9" * 6
    full = {"exposure": Exposure.FULL, "masker": Masker(Exposure.FULL, True)}
    current = _collect(_parameters(("undo_tablespace", f"scott/{secret}@db")), **full)
    assert current.settings[0]["value"] == "******@db"


def test_settings_cut_at_the_limit_are_truncated() -> None:
    nls = {sql.NLS_PARAMETERS: (NLS, [("NLS_SORT", "BINARY", "BINARY"), ("NLS_COMP", "BINARY", "BINARY")])}
    current = _collect(nls, limits=RowLimits(max_settings=2))
    assert _section(current, "settings")["truncated"] is True
    assert [setting["name"] for setting in current.settings] == ["statistics_level", "open_cursors"]


def test_nls_settings_use_the_remaining_settings_budget() -> None:
    nls = (NLS, [("NLS_SORT", "BINARY", "BINARY"), ("NLS_COMP", "BINARY", "BINARY"), ("NLS_TERRITORY", "US", "US")])
    answers = _parameters(("open_cursors", "300")) | {sql.NLS_PARAMETERS: nls}
    current = _collect(answers, limits=RowLimits(max_settings=3))
    assert _section(current, "settings")["truncated"] is True
    assert [setting["name"] for setting in current.settings] == ["open_cursors", "NLS_SORT", "NLS_COMP"]


def test_settings_within_the_limit_are_not_truncated() -> None:
    assert _section(_collect(), "settings")["truncated"] is False


def test_nls_does_not_exceed_max_settings_and_marks_exact_boundary_truncated() -> None:
    params = _parameters(("statistics_level", "TYPICAL"), ("open_cursors", "300"))
    nls_one = {sql.NLS_PARAMETERS: (NLS, [("NLS_SORT", "BINARY", "BINARY")])}
    current = _collect(params | nls_one, limits=RowLimits(max_settings=2))
    source = data_source(current)
    section = _section(current, "settings")
    assert [setting["name"] for setting in current.settings] == ["statistics_level", "open_cursors"]
    assert section["truncated"] is True
    assert source["truncated"] is True

    nls_empty = {sql.NLS_PARAMETERS: (NLS, [])}
    exact = _collect(params | nls_empty, limits=RowLimits(max_settings=2))
    assert [setting["name"] for setting in exact.settings] == ["statistics_level", "open_cursors"]
    assert _section(exact, "settings")["truncated"] is False


def test_denied_parameters_leave_the_settings_of_the_session() -> None:
    current = _collect({sql.PARAMETERS: DENIED})
    section = _section(current, "settings")
    assert section["status"] == "AVAILABLE"
    assert section["reason"] == "SYS.V_$PARAMETER is inaccessible; showing session and database NLS settings only."
    assert "GRANT READ ON SYS.V_$PARAMETER TO" in section["hint"]
    assert (current.statistics_level, "open_cursors_parameter" in _signs(current)) == ("UNKNOWN", False)


def test_denied_settings_are_skipped_with_the_grant_and_the_form_for_amazon_rds() -> None:
    section = _section(_collect({sql.PARAMETERS: DENIED, sql.NLS_PARAMETERS: DENIED}), "settings")
    assert section["status"] == "SKIPPED"
    assert "GRANT READ ON SYS.V_$PARAMETER TO" in section["hint"]
    assert "rdsadmin.rdsadmin_util.grant_sys_object('V_$PARAMETER'" in section["hint"]


def test_settings_that_ran_out_of_time_are_failed_with_both_reasons() -> None:
    section = _section(_collect({sql.PARAMETERS: TIMEOUT, sql.NLS_PARAMETERS: TIMEOUT}), "settings")
    assert (section["status"], section["hint"]) == ("FAILED", None)
    assert "SYS.V_$PARAMETER; missing rows are unknown." in section["reason"]
    assert "SYS.NLS_SESSION_PARAMETERS; missing rows are unknown." in section["reason"]


# ported: OracleInsightServiceTests.degradesGracefullyForTier1UserAndSkipsUserViewsWhenLoginDiffersFromCurrentSchema
def test_an_account_without_server_views_keeps_the_signs_of_its_schema() -> None:
    server = [key for key in ANSWERS if "SYS.V_$" in key]
    current = _collect(dict.fromkeys(server, DENIED))
    section = _section(current, "vital-signs")
    assert list(_signs(current)) == ["schema_invalid_objects"]
    assert section["status"] == "AVAILABLE"
    assert section["reason"] == (
        f"Server-wide vital signs are incomplete because {', '.join(SERVER_VIEWS)} are inaccessible; "
        "schema-scoped indicators remain visible."
    )
    assert f"GRANT READ ON {', '.join(SERVER_VIEWS)} TO" in section["hint"]


def test_a_denied_view_does_not_hide_one_that_ran_out_of_time() -> None:
    section = _section(_collect({sql.SGA_INFO: DENIED, sql.SYSSTAT_CONTAINER: TIMEOUT}), "vital-signs")
    assert "because SYS.V_$SGAINFO is inaccessible" in section["reason"]
    assert "while reading SYS.V_$CON_SYSSTAT; missing rows are unknown." in section["reason"]


def test_a_denied_object_catalog_leaves_the_invalid_objects_unknown() -> None:
    current = _collect({sql.SCHEMA_INVALID_OBJECTS: DENIED})
    assert "schema_invalid_objects" not in _signs(current)
    assert _section(current, "vital-signs")["reason"] == (
        "Object SYS.ALL_OBJECTS is missing or inaccessible to the connected account."
    )


def test_a_denied_server_view_does_not_hide_a_denied_object_catalog() -> None:
    reason = _section(_collect({sql.SCHEMA_INVALID_OBJECTS: DENIED, sql.SGA_INFO: DENIED}), "vital-signs")["reason"]
    assert "Object SYS.ALL_OBJECTS is missing" in reason
    assert "because SYS.V_$SGAINFO is inaccessible" in reason


@pytest.mark.parametrize(("error", "status"), [(DENIED, "SKIPPED"), (TIMEOUT, "FAILED")])
def test_vital_signs_without_any_answer_are_not_available(error: Exception, status: str) -> None:
    section = _section(_collect(dict.fromkeys(ANSWERS, error)), "vital-signs")
    assert section["status"] == status


def test_after_a_lost_connection_nothing_more_is_sent() -> None:
    current = _collect({sql.PARAMETERS: oracle_error("ORA-03113")})
    assert _sent(current) == [sql.PARAMETERS]
    assert [_section(current, key)["status"] for key in ("settings", "vital-signs")] == ["FAILED", "SKIPPED"]
    assert _section(current, "vital-signs")["reason"] == "Not queried after connection failure."


def test_a_session_without_a_schema_sends_no_statement_about_one() -> None:
    current = _collect(context={"con_id": "3"})
    assert sql.SCHEMA_INVALID_OBJECTS not in _sent(current)


def test_the_schema_is_bound() -> None:
    sent = dict(_collect().conn.sent)
    assert sent[sql.SCHEMA_INVALID_OBJECTS] == {"schema": "APP", "cap": 2}
