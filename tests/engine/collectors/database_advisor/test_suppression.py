"""The database report's ``suppression`` block: each dismissed finding and what the last scan says about it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.database_advisor.catalog import Source
from sharpit.engine.collectors.database_advisor.report import DatabaseAdvisorService
from sharpit.engine.masking import Exposure, Masker

RULE = "DB-SCHEMA-001"  # a table without a primary key


def _source(name: str, *tables: str, status: str = "AVAILABLE") -> Source:
    column = {"name": "id", "type": "INTEGER", "nullable": False, "autoincrement": False}
    rows = [
        {"schema": None, "name": table, "truncated": False, "primaryKeyName": None, "columns": [column]}
        | {"primaryKey": [], "foreignKeys": [], "indexes": []}
        for table in tables
    ]
    catalog: dict[str, Any] = {"dialect": "sqlite", "tables": rows, "tableCount": len(rows), "truncated": False}
    return Source(name, "sqlite", "driver", status, None, catalog | {"complete": True, "diagnostics": [], "server": {}})


def _identity(source: str, table: str) -> str:
    return f"ds={source}|table={table}"


@pytest.fixture
def store(tmp_path: Path) -> DismissalStore:
    return DismissalStore(tmp_path)


@pytest.fixture
def service(store: DismissalStore) -> DatabaseAdvisorService:
    return DatabaseAdvisorService(store, Masker(Exposure.MASKED, True), max_retained=100)


def _states(report: dict[str, Any]) -> dict[str, str]:
    return {row["identity"]: row["state"] for row in report["suppression"]["findings"]}


def test_a_dismissed_table_is_matched_and_counted(service: DatabaseAdvisorService, store: DismissalStore) -> None:
    # ported: DatabaseFindingSuppressionTests.dismissingOneTableLowersTheActiveCountAndKeepsTheScanIntact
    store.dismiss_finding(RULE, _identity("main", "a"))

    suppression = service.scan([_source("main", "a", "b")])["suppression"]

    assert suppression["findings"] == [{"ruleId": RULE, "identity": _identity("main", "a"), "state": "MATCHED"}]
    assert suppression["suppressedFindings"] == 1
    assert suppression["incompleteRules"] == []


def test_a_rule_dismissed_whole_suppresses_no_single_finding(
    service: DatabaseAdvisorService, store: DismissalStore
) -> None:
    # ported: DatabaseFindingSuppressionTests.aRuleDismissedWholeKeepsPrecedenceOverItsDismissedFindings
    store.dismiss_finding(RULE, _identity("main", "a"))
    store.add(RULE)

    report = service.scan([_source("main", "a")])

    assert _states(report) == {_identity("main", "a"): "MATCHED"}
    assert report["suppression"]["suppressedFindings"] == 0


def test_a_table_that_no_longer_fires_is_orphaned_on_its_own_datasource(
    service: DatabaseAdvisorService, store: DismissalStore
) -> None:
    # ported: DatabaseFindingSuppressionTests.aTableThatNoLongerFiresIsOrphanedAndAnotherAdvisorsFindingIsNotListed
    for source in ("main", "unread", "gone"):
        store.dismiss_finding(RULE, _identity(source, "x"))
    store.dismiss_finding("RAPI-MAP-001", "GET /items")

    report = service.scan([_source("main", "a"), _source("unread", status="FAILED")])

    assert _states(report) == {
        _identity("main", "x"): "ORPHANED",
        _identity("unread", "x"): "UNVERIFIED",
        _identity("gone", "x"): "UNVERIFIED",
    }


def test_a_rule_the_advisor_does_not_have_is_named_so_before_and_after_a_scan(
    service: DatabaseAdvisorService, store: DismissalStore
) -> None:
    store.dismiss_finding("DB-GONE-001", "ds=main|table=a")
    store.dismiss_finding(RULE, _identity("main", "b"))

    before, after = service.report(), service.scan([_source("main", "a")])

    assert _states(before) == {"ds=main|table=a": "UNKNOWN_RULE", _identity("main", "b"): "UNVERIFIED"}
    assert _states(after) == {"ds=main|table=a": "UNKNOWN_RULE", _identity("main", "b"): "ORPHANED"}


def test_the_dismissed_findings_keep_their_order_while_all_are_listed(
    service: DatabaseAdvisorService, store: DismissalStore
) -> None:
    store.dismiss_finding(RULE, _identity("main", "noted"), "Accepted")
    store.dismiss_finding(RULE, _identity("main", "bare"))

    assert list(_states(service.report())) == [_identity("main", "noted"), _identity("main", "bare")]


def test_findings_without_a_note_are_listed_first_when_the_list_is_cut(
    service: DatabaseAdvisorService, store: DismissalStore
) -> None:
    # ported: HibernateFindingSuppressionTests.suppressionCountsFindingsWithoutNoteAndPropagatesNoteRequiredPolicyEvenWhenEmpty  # noqa: E501
    noted = [_identity("main", f"noted{index}") for index in range(100)]
    for identity in noted:
        store.dismiss_finding(RULE, identity, "Accepted")
    bare = [_identity("main", f"bare{index}") for index in range(2)]
    for identity in bare:
        store.dismiss_finding(RULE, identity)

    suppression = service.report()["suppression"]

    assert [row["identity"] for row in suppression["findings"]] == [*bare, *noted[:98]]
    assert suppression["omitted"] == 2
    assert suppression["withoutNote"] == 2


def test_a_listed_identity_is_masked(service: DatabaseAdvisorService, store: DismissalStore) -> None:
    secret = "ds=postgresql://app:hunter2secret@db/shop|table=a"
    store.dismiss_finding(RULE, secret)

    [row] = service.report()["suppression"]["findings"] or [{"identity": secret}]

    assert "hunter2secret" not in row["identity"]


@pytest.mark.parametrize("others", [[_source("main|ro", status="FAILED")], []], ids=["not-read", "not-in-the-scan"])
def test_a_dismissal_on_a_datasource_whose_name_holds_a_separator_is_not_orphaned_by_another(
    service: DatabaseAdvisorService, store: DismissalStore, others: list[Source]
) -> None:
    store.dismiss_finding(RULE, _identity("main|ro", "a"))

    report = service.scan([_source("main", "b"), *others])

    assert _states(report) == {_identity("main|ro", "a"): "UNVERIFIED"}


def test_a_dismissal_on_a_datasource_whose_name_holds_a_separator_is_orphaned_by_its_own_scan(
    service: DatabaseAdvisorService, store: DismissalStore
) -> None:
    store.dismiss_finding(RULE, _identity("main|ro", "a"))

    report = service.scan([_source("main", "b"), _source("main|ro", "b")])

    assert _states(report) == {_identity("main|ro", "a"): "ORPHANED"}
