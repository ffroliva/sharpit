"""The dicts of the Oracle report: BootUI's keys, its section order and scopes, unknown never shown as zero."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, oracle_error, state

from sharpit.engine.collectors.oracle import common, dto, sections
from sharpit.engine.collectors.oracle.values import counter, micros_to_millis
from sharpit.engine.masking import MASK, Exposure, Masker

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
    current.query("SYS.V_$VERSION", common.queries.VERSION_V_DOLLAR, {}, 1, "INSTANCE")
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


# ported: OracleDtoTests.exactUnsignedSignaturesAndUnknownTimingsRemainDistinctFromObservedZero
def test_a_signature_is_exact_in_json_and_an_unknown_time_is_null() -> None:
    row: dict[str, Any] = {"force_matching_signature": 18446744073709551615, "disk_reads": 0, "sorts": None}
    shown = {
        "forceMatchingSignature": counter(row["force_matching_signature"]),
        "cpuTimeMs": micros_to_millis(0, timed=False),
        "userIoWaitMs": micros_to_millis(0, timed=True),
        "diskReads": counter(row["disk_reads"]),
        "sorts": counter(row["sorts"]),
    }
    assert json.dumps(shown) == (
        '{"forceMatchingSignature": "18446744073709551615", "cpuTimeMs": null, "userIoWaitMs": 0.0, '
        '"diskReads": "0", "sorts": null}'
    )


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
    shown = common.section_dto(section)
    assert (shown["status"], shown["reason"], shown["hint"]) == ("SKIPPED", "One. Two.", "first")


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
    current = state(FakeOracleConnection({common.queries.VERSION_V_DOLLAR: oracle_error("DPY-4011")}))
    current.query("SYS.V_$VERSION", common.queries.VERSION_V_DOLLAR, {}, 1, "INSTANCE")
    assert common.data_source(current)["status"] == "PARTIAL"


@pytest.mark.parametrize(("level", "collection"), [("UNKNOWN", "UNKNOWN"), ("BASIC", "DISABLED"), ("ALL", "ENABLED")])
def test_collection_is_unknown_until_the_statistics_level_was_read(level: str, collection: str) -> None:
    current = state(statistics_level=level)
    current.query("SYS.V_$VERSION", common.queries.VERSION_V_DOLLAR, {}, 1, "INSTANCE")
    assert [capability["collection"] for capability in current.capabilities] == [collection]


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
    assert current.sections["waits"].row_count == 50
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
