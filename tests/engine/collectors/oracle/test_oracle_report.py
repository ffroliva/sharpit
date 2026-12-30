"""The dicts of the Oracle report: BootUI's keys, its section order and scopes, unknown never shown as zero."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, budget, oracle_error, state

from sharpit.engine.collectors.oracle import common, dto, sections
from sharpit.engine.collectors.oracle.queries import VERSION_V_DOLLAR, Rows
from sharpit.engine.masking import MASK, Exposure, Masker

LEGACY = common.queries.VERSION_PRODUCT_COMPONENT_LEGACY
# generated once from the Java records of BootUI 2.8.0
RECORDS: dict[str, list[str]] = json.loads(
    (Path(__file__).parents[3] / "fixtures" / "oracle" / "record_keys.json").read_text(encoding="utf-8")
)["records"]


@pytest.mark.parametrize("record", RECORDS)
def test_a_record_has_the_keys_of_the_java_record_in_its_order(record: str) -> None:
    name = "InsightReport" if record == "OracleInsightReport" else record.removeprefix("Oracle").removesuffix("Dto")
    assert list(getattr(dto, name).__annotations__) == RECORDS[record]


def test_the_dicts_that_are_built_have_the_keys_of_the_java_records() -> None:
    current = state()
    current.query("waits", "SYS.V_$VERSION", VERSION_V_DOLLAR, {}, 1, "INSTANCE")
    source = common.data_source(current)
    assert list(source) == RECORDS["OracleDataSourceDto"]
    assert list(common.empty_data_source("orders", "why")) == RECORDS["OracleDataSourceDto"]
    assert list(source["sections"][0]) == RECORDS["OracleSectionDto"]
    assert list(source["capabilities"][0]) == RECORDS["OracleCapabilityDto"]
    assert list(common.insight_report("NOT_READ", None)) == RECORDS["OracleInsightReport"]


# ported: OracleDtoTests.reportOwnsItsCollectionsAndKeepsUnknownTimestamps
def test_a_report_owns_its_lists_and_keeps_unknown_times() -> None:
    limitations = ["partial"]
    report = common.insight_report("NOT_READ", None, limitations=limitations)
    limitations.clear()
    assert report["limitations"] == ["partial"]
    assert report["dataSources"] == []
    assert report["diagnostics"] == []
    assert report["readAt"] is None


# ported: OracleDtoTests.allDatasourceListsAreImmutableDefensiveCopies
def test_a_data_source_owns_its_lists() -> None:
    current = state()
    source: dict[str, Any] = dict(common.data_source(current))
    lists = [value for value in vars(current).values() if isinstance(value, list)]
    for value in lists:
        value.append("must not leak")
    assert len(lists) == 12
    assert [key for key, value in source.items() if isinstance(value, list) and "must not leak" in value] == []


@pytest.mark.parametrize(
    ("con_id", "container", "scope"), [("3", "3", "CONTAINER"), (0, "0", "INSTANCE"), (None, None, "INSTANCE")]
)
def test_sections_are_in_bootuis_order_with_the_scope_of_the_session(con_id: Any, container: Any, scope: str) -> None:
    source = common.data_source(state(context={"con_id": con_id}))
    assert source["containerId"] == container
    assert [(section["id"], section["scope"]) for section in source["sections"]] == [
        ("vital-signs", scope),
        ("sessions", "CONTAINER"),
        ("statements", "SELECTED_SCHEMA"),
        ("waits", scope),
        ("tables", "SELECTED_SCHEMA"),
        ("indexes", "SELECTED_SCHEMA"),
        ("storage", "CONTAINER"),
        ("settings", "SESSION"),
    ]


def test_a_section_keeps_each_reason_once_and_the_first_hint() -> None:
    section = common.SectionState("waits", "Waits", "INSTANCE", skipped=True)
    for reason in ["One.", None, "Two.", "One."]:
        section.reason(reason)
    section.suggest("first")
    section.suggest("second")
    section.row_count = 7
    shown = common.section_dto(section)
    assert (shown["status"], shown["reason"], shown["hint"]) == ("SKIPPED", "One. Two.", "first")
    assert (shown["rowCount"], shown["truncated"]) == (7, False)


def test_a_section_takes_over_the_cut_and_the_reason_of_its_rows() -> None:
    section = common.SectionState("waits", "Waits", "INSTANCE")
    for rows in [Rows([], truncated=True), Rows([], reason="Budget."), Rows([])]:
        section.took(rows)
    assert (section.truncated, section.reasons) == (True, ["Budget."])


@pytest.mark.parametrize(
    ("free_looks", "cap", "kept", "truncated"), [(3, 9, 2, False), (2, 1, 1, True)], ids=["in the middle", "at the cap"]
)
def test_a_read_that_the_budget_ends_between_two_rows_is_partial(
    free_looks: int, cap: int, kept: int, truncated: bool
) -> None:
    conn = FakeOracleConnection({VERSION_V_DOLLAR: (["banner"], [("a",), ("b",), ("c",)])})
    current = state(conn, budget=budget(free_looks))
    rows = current.query("waits", "SYS.V_$VERSION", VERSION_V_DOLLAR, {}, cap, "INSTANCE").rows
    assert rows is not None
    source = common.data_source(current)
    shown = next(section for section in source["sections"] if section["id"] == "waits")
    reason = (
        "Read budget exhausted while consuming results; completed rows are retained and remaining rows are unknown."
    )
    assert len(rows.values) == kept
    assert (shown["reason"], shown["truncated"], source["status"]) == (reason, truncated, "PARTIAL")
    assert [capability["reason"] for capability in current.capabilities] == [reason]


@pytest.mark.parametrize(
    ("own", "shown"),
    [
        (None, "Object SYS.V_$VERSION is missing or inaccessible to the connected account."),
        ("Ages are unknown.", "Ages are unknown."),
    ],
)
def test_a_read_that_failed_is_named_even_when_the_collector_says_nothing(own: str | None, shown: str) -> None:
    current = state(FakeOracleConnection({VERSION_V_DOLLAR: oracle_error("ORA-00942")}))
    current.query("waits", "SYS.V_$VERSION", VERSION_V_DOLLAR, {}, 1, "INSTANCE")
    current.sections["waits"].reason(own)
    source = common.data_source(current)
    reasons = {section["id"]: section["reason"] for section in source["sections"] if section["reason"]}
    assert (list(reasons), source["status"]) == (["waits"], "PARTIAL")
    assert reasons["waits"] == shown


def test_a_cut_section_is_shown_on_every_level() -> None:
    current = state()
    assert common.data_source(current)["truncated"] is False
    current.sections["waits"].truncated = True
    source = common.data_source(current)
    assert [section["id"] for section in source["sections"] if section["truncated"]] == ["waits"]
    assert source["truncated"] is True
    assert common.insight_report("PARTIAL", None, data_sources=[source])["truncated"] is True


def test_a_report_counts_the_data_sources_that_were_read() -> None:
    read, unread = common.data_source(state()), common.empty_data_source("billing", "why")
    report = common.insight_report("PARTIAL", None, data_sources=[read, unread])
    assert (report["dataSourcesRead"], report["truncated"]) == (1, False)
    assert (unread["name"], unread["status"], unread["message"]) == ("billing", "ERROR", "why")
    assert {key for key, value in unread.items() if value not in (None, [])} == {
        "name",
        "status",
        "message",
        "readAt",
        "truncated",
    }


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({}, "READ"),
        ({"reasons": ["Partly."]}, "PARTIAL"),
        ({"truncated": True}, "PARTIAL"),
        ({"skipped": True}, "PARTIAL"),
        ({"failed": True}, "PARTIAL"),
    ],
)
def test_one_incomplete_section_makes_the_read_partial(change: dict[str, Any], status: str) -> None:
    current = state()
    for name, value in change.items():
        setattr(current.sections["waits"], name, value)
    assert common.data_source(current)["status"] == status


def test_a_read_without_an_available_section_is_an_error() -> None:
    current = state()
    for section in current.sections.values():
        section.skipped = True
    assert common.data_source(current)["status"] == "ERROR"


def test_a_lost_connection_is_never_a_complete_read() -> None:
    current = state(FakeOracleConnection({VERSION_V_DOLLAR: oracle_error("DPY-4011")}))
    current.query("waits", "SYS.V_$VERSION", VERSION_V_DOLLAR, {}, 1, "INSTANCE")
    assert common.data_source(current)["status"] == "PARTIAL"


@pytest.mark.needs_sqlalchemy
@pytest.mark.parametrize("code", ["ORA-02396", "ORA-01033", "DPY-4011"])
def test_what_was_read_stays_when_sqlalchemy_gives_the_connection_up(code: str) -> None:
    """SQLAlchemy itself decides which codes end a connection; the next statement then raises without a code."""
    from tests.engine.test_sqla_read_only_oracle import _engine, _outcome, _Server  # noqa: PLC0415

    server = _Server(fail={LEGACY: [code]})

    def collect(conn: Any) -> Any:
        current = state(conn)
        done = current.query("waits", "SYS.V_$VERSION", VERSION_V_DOLLAR, {}, 1, "INSTANCE")
        after = [current.query("waits", "SYS.V_$SESSION", sql, {}, 1, "INSTANCE") for sql in (LEGACY, VERSION_V_DOLLAR)]
        return len(done.rows.values if done.rows else []), [outcome.reason for outcome in after], current.lost

    result, _ran = _outcome(_engine(server), server, collect)
    lost = "The Oracle connection became unusable; remaining sections were not queried."
    assert result == (1, [lost, "Skipped after connection failure."], True)


def test_an_error_without_a_code_on_a_connection_that_was_given_up_ends_the_read() -> None:
    conn = FakeOracleConnection(
        {VERSION_V_DOLLAR: RuntimeError("Can't reconnect until invalid transaction is rolled back")}
    )
    conn.invalidated = True
    current = state(conn)
    raised, reason = "", None
    try:
        reason = current.query("waits", "SYS.V_$VERSION", VERSION_V_DOLLAR, {}, 1, "INSTANCE").reason
    except RuntimeError as error:
        raised = str(error)
    assert raised == ""
    assert reason == "The Oracle connection became unusable; remaining sections were not queried."


@pytest.mark.parametrize(("level", "collection"), [(None, "UNKNOWN"), ("BASIC", "DISABLED"), ("ALL", "ENABLED")])
def test_collection_follows_the_statistics_level_also_for_the_view_that_states_it(level: Any, collection: str) -> None:
    current = state()
    current.query("waits", "SYS.V_$PARAMETER", VERSION_V_DOLLAR, {}, 1, "INSTANCE")
    if level is not None:
        current.statistics_level = level  # known only once the view was read
    current.query("waits", "SYS.V_$VERSION", VERSION_V_DOLLAR, {}, 1, "INSTANCE")
    current.query("waits", "SYS.V_$VERSION", VERSION_V_DOLLAR, {}, 1, "INSTANCE")
    assert [(shown["source"], shown["collection"]) for shown in common.data_source(current)["capabilities"]] == [
        ("SYS.V_$PARAMETER", collection),
        ("SYS.V_$VERSION", collection),
    ]


def test_what_was_not_read_is_null() -> None:
    source = common.data_source(state(context={}))
    assert {key for key, value in source.items() if value is None} == {
        "schemaName",
        "sessionUser",
        "containerName",
        "containerId",
        "instanceName",
        "instanceNumber",
        "databaseName",
        "databaseRole",
        "serviceName",
        "serverVersion",
        "serverBanner",
        "racCluster",
        "probeSid",
        "message",
    }


def test_names_of_the_session_follow_the_exposure() -> None:
    hidden = state(masker=Masker(Exposure.METADATA_ONLY, True), exposure=Exposure.METADATA_ONLY)
    source = common.data_source(hidden)
    assert (source["schemaName"], source["sessionUser"], source["containerName"]) == (MASK, MASK, "FREEPDB1")
    assert source["serviceName"] == MASK


def test_the_names_of_the_session_are_shown_without_a_login() -> None:
    login = "".join(["scott/", "ti", "ger42", "@db"])
    names = {"service_name": login, "db_name": login, "instance_name": "free", "instance_number": 1}
    source = common.data_source(state(context=names, masker=Masker(Exposure.FULL, True), exposure=Exposure.FULL))
    assert (source["serviceName"], source["databaseName"]) == (f"{MASK}@db", f"{MASK}@db")
    assert (source["instanceName"], source["instanceNumber"]) == ("free", "1")


@pytest.mark.parametrize(
    ("context", "owns"),
    [
        ({"current_schema": "APP", "session_user": "APP"}, True),
        ({"current_schema": "APP", "session_user": "LOGIN"}, False),
        ({"current_schema": " ", "session_user": " "}, False),
        ({}, False),
    ],
)
def test_the_views_of_the_login_describe_the_schema_only_when_both_are_one(context: dict[str, str], owns: bool) -> None:
    assert state(context=context).owns_schema is owns


def test_the_hint_names_every_view_and_the_command_of_amazon_rds() -> None:
    assert common.grant_hint("SYS.V_$SESSION", "SYS.V_$LOCK") == (
        "Least-privilege option: ask a DBA for GRANT READ ON SYS.V_$SESSION, SYS.V_$LOCK TO <app_user> (on Amazon RDS: "
        "EXEC rdsadmin.rdsadmin_util.grant_sys_object('V_$SESSION', '<app_user>', 'READ')). SELECT_CATALOG_ROLE is a "
        "broader development-only shortcut."
    )


def _install(monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...], ran: list[str]) -> None:
    def fill(name: str, current: common.State) -> None:
        ran.append(name)
        rows: Any = [{}] * 60
        current.wait_events[:] = rows
        current.vital_signs[:], current.time_model[:] = rows[:2], rows[:3]
        current.sessions[:], current.lock_waits[:] = rows[:7], rows[:4]

    for name in names:
        module = ModuleType(name)
        module.collect = lambda current, name=name: fill(name, current)  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, f"sharpit.engine.collectors.oracle.{name}", module)


def test_the_collectors_run_in_order_and_their_rows_are_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []
    _install(monkeypatch, sections.COLLECTORS, ran)
    current = state()
    sections.collect_all(current)
    assert ran == ["vitals", "sessions", "statements", "waits", "objects", "storage"]
    assert [current.sections[key].row_count for key in ("vital-signs", "sessions", "waits")] == [5, 11, 50]
    assert len(common.data_source(current)["waitEvents"]) == 50


def test_an_absent_collector_is_an_error_and_not_an_empty_section(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, sections.COLLECTORS, [])
    monkeypatch.setitem(sys.modules, "sharpit.engine.collectors.oracle.storage", None)
    missing = ""
    try:
        sections.collect_all(state())
    except ModuleNotFoundError as error:
        missing = str(error.name)
    assert missing == "sharpit.engine.collectors.oracle.storage"
