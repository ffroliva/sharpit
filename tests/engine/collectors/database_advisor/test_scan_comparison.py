"""Two database scans compared per datasource: what a rule read in full may be called fixed, everything else is
unknown (BootUI ``DatabaseAdvisorScanner``'s coverage marks)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.database_advisor import RULES, rules_orm
from sharpit.engine.collectors.database_advisor.catalog import Outcome, PartialHits, Pool, Source
from sharpit.engine.collectors.database_advisor.report import DatabaseAdvisorService
from sharpit.engine.masking import Exposure, Masker


def _column(name: str, type_: str = "INTEGER", nullable: bool | None = False) -> dict[str, Any]:
    return {"name": name, "type": type_, "nullable": nullable, "autoincrement": False}


def _table(name: str, *columns: dict[str, Any], pk: tuple[str, ...] = ("id",), **parts: Any) -> dict[str, Any]:
    table: dict[str, Any] = {"schema": None, "name": name, "truncated": False, "primaryKeyName": None}
    table |= {"columns": [_column("id"), *columns], "primaryKey": list(pk), "foreignKeys": [], "indexes": []}
    return table | parts


def _fk(name: str, column: str, table: str, **options: str) -> dict[str, Any]:
    return {"name": name, "columns": [column], "referredSchema": None, "referredTable": table,
            "referredColumns": ["id"], "options": options}  # fmt: skip


def _source(name: str, *tables: dict[str, Any], dialect: str = "sqlite", **facts: Any) -> Source:
    catalog: dict[str, Any] = {"dialect": dialect, "tables": list(tables), "tableCount": len(tables)}
    catalog |= {
        "truncated": False,
        "complete": True,
        "diagnostics": [],
        "server": {},
        "orm": rules_orm.facts(()),
    } | facts
    return Source(name, dialect, "driver", "AVAILABLE", None, catalog, logger_level=30)


def _declared(name: str, *columns: dict[str, Any], **parts: Any) -> dict[str, Any]:
    base = {"length": None, "precision": None, "scale": None, "identity": False, "primaryKey": False,
            "enumMaxValue": None, "enumMaxLength": None, "enumUnreadable": False, "sequence": None}  # fmt: skip
    table: dict[str, Any] = {"name": name, "schema": None, "columns": [base | c for c in columns]}
    return table | {"uniques": [], "indexes": [], "foreignKeys": [], "joinNullabilities": []} | parts


def _orm(*tables: dict[str, Any], errors: tuple[str, ...] = (), **parts: Any) -> dict[str, Any]:
    return {"tables": list(tables), "relationships": [], "errors": list(errors)} | parts


def _failed(source: Source) -> Source:
    return replace(source, status="FAILED", message="refused", catalog={})


def _partial(source: Source) -> Source:
    return replace(source, status="PARTIAL", catalog={**source.catalog, "complete": False})


NO_KEY, KEYED = _table("t", pk=()), _table("t")
MAIN, OTHER = _source("main", NO_KEY), _source("other", NO_KEY)
MAIN_FIXED, OTHER_FIXED = _source("main", KEYED), _source("other", KEYED)
NO_KEY_TEXT = "Datasource `{}`: table `t` has no primary key."


@pytest.fixture
def service(tmp_path: Path) -> DatabaseAdvisorService:
    return DatabaseAdvisorService(DismissalStore(tmp_path), Masker(Exposure.MASKED, True), max_retained=10_000)


def _changes(service: DatabaseAdvisorService, *scans: list[Source]) -> dict[str, Any]:
    return [service.scan(sources) for sources in scans][-1]["violationDetails"]["changes"]


def _resolved(changes: dict[str, Any]) -> list[str]:
    return [r["text"] for r in changes["resolved"]]


def test_a_fixed_finding_is_resolved_on_its_own_datasource(service: DatabaseAdvisorService) -> None:
    changes = _changes(service, [MAIN, OTHER], [MAIN_FIXED, OTHER])
    assert _resolved(changes) == [NO_KEY_TEXT.format("main")]
    assert (changes["unchangedCount"], changes["unverifiedCount"], changes["complete"]) == (1, 0, True)


# ported: DatabaseAdvisorScannerTests.aDatasourceThatIsUnreadableOrAbsentNeverMakesItsFindingsLookResolved
@pytest.mark.parametrize(
    ("unread", "note"),
    [(_failed, "Datasource other could not be read."), (_partial, "Datasource other was read only in part.")],
)
def test_an_unread_datasource_is_unknown_and_does_not_block_the_others(
    service: DatabaseAdvisorService, unread: Any, note: str
) -> None:
    changes = _changes(service, [MAIN, OTHER], [MAIN_FIXED, unread(OTHER_FIXED)])
    assert _resolved(changes) == [NO_KEY_TEXT.format("main")]
    assert changes["unverifiedCount"] == 1
    assert changes["complete"] is False
    assert note in changes["notes"]


def test_a_datasource_that_is_gone_is_unknown(service: DatabaseAdvisorService) -> None:
    changes = _changes(service, [MAIN, OTHER], [MAIN])
    assert (changes["resolvedCount"], changes["unverifiedCount"]) == (0, 1)


def test_a_finding_of_a_datasource_the_previous_scan_did_not_read_is_not_new(service: DatabaseAdvisorService) -> None:
    changes = _changes(service, [MAIN, _failed(OTHER)], [MAIN, OTHER])
    assert (changes["newCount"], changes["unverifiedCount"]) == (0, 1)


def test_a_datasource_name_that_starts_like_another_keeps_its_own_coverage(service: DatabaseAdvisorService) -> None:
    longer = _source("main|table=x", NO_KEY)
    changes = _changes(service, [MAIN, longer], [MAIN_FIXED, _failed(longer)])
    assert _resolved(changes) == [NO_KEY_TEXT.format("main")]
    assert changes["unverifiedCount"] == 1


def test_a_rule_that_failed_resolves_nothing(service: DatabaseAdvisorService) -> None:
    broken = _source("main", {k: v for k, v in KEYED.items() if k != "primaryKey"})
    changes = _changes(service, [MAIN], [broken])
    assert (changes["resolvedCount"], changes["unverifiedCount"]) == (0, 1)


def test_no_readable_datasource_is_not_compared(service: DatabaseAdvisorService) -> None:
    changes = _changes(service, [MAIN], [_failed(MAIN)])
    assert changes["notes"] == [
        "This scan could not evaluate any rule, so it was not compared with the previous scan.",
        "No physical schema could be read, so no rule could run.",
    ]


INDEXED = _declared("t", indexes=[{"name": "ix", "unique": False, "columns": [{"name": "id", "ascending": None}]}])


def test_a_declaration_that_was_removed_is_resolved(service: DatabaseAdvisorService) -> None:
    plain = _table("t", _column("n"), pk=("n",))
    before = _source("main", plain, orm=_orm(INDEXED))
    changes = _changes(service, [before], [_source("main", plain, orm=_orm(_declared("t")))])
    assert [r["ruleId"] for r in changes["resolved"]] == ["DB-HIB-011"]


def test_models_read_only_in_part_resolve_no_orm_finding(service: DatabaseAdvisorService) -> None:
    before = _source("main", KEYED, orm=_orm(_declared("gone")))
    after = _source("main", KEYED, orm=_orm(errors=("A mapper could not be read (KeyError).",)))
    changes = _changes(service, [before], [after])
    assert (changes["resolvedCount"], changes["unverifiedCount"]) == (0, 1)


def test_a_model_finding_is_resolved_once_whatever_datasource_reported_it(service: DatabaseAdvisorService) -> None:
    joined = {"class": "app.User", "display": "User", "declared_on": "app.User", "key": "pets", "lazy": "joined"}
    joined |= {"strategy": "joined", "uselist": True}
    before = [_source(name, KEYED, orm=_orm(relationships=[joined])) for name in ("main", "other")]
    after = [_source("main", KEYED, orm=_orm()), _failed(OTHER)]
    changes = _changes(service, before, after)
    assert [r["ruleId"] for r in changes["resolved"]] == ["DB-SQLA-001"]


def test_a_shape_that_left_the_sql_trace_window_is_not_fixed(service: DatabaseAdvisorService) -> None:
    window = {"statements": 9, "shapes": [{"key": "k", "executions": 9, "variants": 9}], "left_out": None}
    changes = _changes(
        service, [_source("main", KEYED, runtime=window)], [_source("main", KEYED, runtime=window | {"shapes": []})]
    )
    assert (changes["resolvedCount"], changes["unverifiedCount"]) == (0, 1)


def _outcome(rule_id: str, source: Source) -> Outcome:
    return next(rule for rule in RULES if rule.definition.id == rule_id).check(source)


def _vendor(dialect: str, fact: str, *rows: dict[str, Any]) -> Source:
    return _source("db", dialect=dialect, vendor={fact: {"rows": list(rows), "truncated": False}})


_SEQUENCE = {"min_value": 1, "max_value": 100, "increment_by": 1}
_OWNER_FK = {"columns": ["owner"], "referredTable": "users", "referredColumns": ["id"]}
_ENUM = {"nullable": False, "enumMaxValue": "LONGEST", "enumMaxLength": 7}
_JOIN = {"class": "app.Pet", "display": "Pet", "key": "owner"}
GAPS = [
    ("DB-SCHEMA-004", _source("db", _table("t", _column("a", "TEXT"), foreignKeys=[_fk("f", "a", "unseen")])), 0),
    (
        "DB-SCHEMA-011",
        _source(
            "db",
            _table("t", _column("a"), foreignKeys=[_fk("f", "a", "p", ondelete="SET NULL")]),
            _table("u", _column("b", nullable=None), foreignKeys=[_fk("g", "b", "p", ondelete="SET NULL")]),
        ),
        1,
    ),
    ("DB-PG-002", _vendor("postgresql", "sequences", {"seq": "s", "last_value": 99} | _SEQUENCE,
                          {"seq": "r", "last_value": None} | _SEQUENCE), 1),
    ("DB-MYSQL-001", _vendor("mysql", "engines", {"tbl": "t", "engine": "MyISAM"}, {"tbl": "v", "engine": None}), 1),
    ("DB-DRIVER-007", replace(_source("db"), echo="info", hide_parameters=None, logger_level=20), 1),
    (
        "DB-HIB-007",
        _source(
            "db",
            _table("pets", _column("owner")),
            _table("toys", _column("owner"), foreignKeys=[_fk("f", "owner", "users")]),
            dialect="postgresql",
            orm=_orm(_declared("pets", foreignKeys=[_OWNER_FK]), _declared("toys", foreignKeys=[_OWNER_FK])),
        ),
        1,
    ),
    (
        "DB-HIB-011",
        _source(
            "db",
            _table("t", pk=()),
            orm=_orm(
                INDEXED | {"indexes": [*INDEXED["indexes"], {"name": "iy", "unique": False,
                                                              "columns": [{"name": "unseen", "ascending": None}]}]}
            ),
        ),
        1,
    ),
    (
        "DB-HIB-012",
        _source(
            "db",
            _table("pets", _column("owner", nullable=True)),
            orm=_orm(_declared("pets", joinNullabilities=[_JOIN | {"columns": ["owner", "unseen"]}])),
        ),
        1,
    ),
    (
        "DB-HIB-013",
        _source(
            "db",
            _table("t", _column("kind", "VARCHAR(3)")),
            orm=_orm(_declared("t", {"name": "kind"} | _ENUM, {"name": "unseen"} | _ENUM)),
        ),
        1,
    ),
    (
        "DB-HIB-014",
        _source(
            "db",
            _table("t"),
            dialect="postgresql",
            vendor={"sequences": {"rows": [], "truncated": False}},
            orm=_orm(
                _declared(
                    "t",
                    {"name": "a", "nullable": False, "sequence": {"name": "s", "schema": None}},
                    {"name": "b", "nullable": False, "sequence": {"name": "s", "schema": "elsewhere"}},
                )
            ),
        ),
        1,
    ),
]  # fmt: skip


@pytest.mark.parametrize(("rule_id", "source", "found"), GAPS, ids=[gap[0] for gap in GAPS])
def test_a_rule_that_could_not_judge_everything_says_so_beside_its_findings(
    rule_id: str, source: Source, found: int
) -> None:
    outcome = _outcome(rule_id, source)
    assert len(outcome) == found
    assert isinstance(outcome, PartialHits)


_FACTS = {
    "sqlite": (),
    "postgresql": (
        "invalidIndexes", "sequences", "replicaIdentity", "unlogged", "emptyPartitioned", "notValid", "fkDetails",
    ),
    "mysql": ("engines", "utf8mb3", "autoIncrement", "invisible", "indexDetails", "unenforcedChecks"),
}  # fmt: skip
_SERVER = {
    "sqlite": {},
    "postgresql": {"max_connections": "100", "superuser_reserved_connections": "3", "idle_session_timeout": "0"},
    "mysql": {"max_connections": "100", "wait_timeout": "28800", "sql_mode": "STRICT_TRANS_TABLES"},
}
_SETTINGS = (
    "statement_timeout",
    "lock_timeout",
    "idle_in_transaction_session_timeout",
    "idle_session_timeout",
    "transaction_timeout",
)


def _healthy(dialect: str, **vendor: Any) -> Source:
    """A source as a scan reads it when nothing failed: no models, a quiet logger, every vendor fact present."""
    facts: dict[str, Any] = {fact: {"rows": [], "truncated": False} for fact in _FACTS[dialect]}
    if dialect == "postgresql":
        rows = [{"name": name, "setting": "1000"} for name in _SETTINGS]
        facts["settings"] = {"rows": rows, "truncated": False}
    source = _source(
        "main",
        KEYED,
        dialect=dialect,
        vendor=facts | vendor,
        orm=rules_orm.facts(()),
        server=_SERVER[dialect],
        server_version_info=(17, 0) if dialect == "postgresql" else (8, 4),
    )
    pool = Pool("QueuePool", 15, False, 1800, True)
    return replace(source, pool=pool, hide_parameters=True, logger_level=30)


@pytest.mark.parametrize("dialect", list(_FACTS))
def test_rules_that_do_not_apply_leave_the_comparison_complete(service: DatabaseAdvisorService, dialect: str) -> None:
    changes = _changes(service, [_healthy(dialect)], [_healthy(dialect)])
    assert changes["notes"] == []
    assert changes["complete"] is True


@pytest.mark.parametrize(
    ("dialect", "fact", "found"),
    [
        ("postgresql", "invalidIndexes", {"error": "permission denied"}),
        ("postgresql", "unlogged", {"rows": [], "truncated": True}),
        ("mysql", "engines", {"error": "permission denied"}),
        ("mysql", "engines", {"rows": [{"tbl": "t", "engine": None}], "truncated": False}),
    ],
    ids=["denied", "cut", "denied-mysql", "in-part"],
)
def test_a_rule_whose_evidence_was_not_read_makes_the_comparison_incomplete(
    service: DatabaseAdvisorService, dialect: str, fact: str, found: dict[str, Any]
) -> None:
    changes = _changes(service, [_healthy(dialect)], [_healthy(dialect, **{fact: found})])
    assert changes["complete"] is False
    assert changes["unverifiedCount"] == 0


def test_a_rule_that_failed_without_an_earlier_finding_makes_the_comparison_incomplete(
    service: DatabaseAdvisorService,
) -> None:
    healthy = _healthy("sqlite")
    broken = {key: value for key, value in KEYED.items() if key != "primaryKey"}
    changes = _changes(service, [healthy], [replace(healthy, catalog={**healthy.catalog, "tables": [broken]})])
    assert changes["unverifiedCount"] == 0
    assert changes["complete"] is False


@pytest.mark.parametrize(("dialect", "version"), [("mariadb", (11, 4)), ("mysql", (8, 0, 15))])
def test_a_server_without_enforced_check_constraints_leaves_the_comparison_complete(
    service: DatabaseAdvisorService, dialect: str, version: tuple[int, ...]
) -> None:
    healthy = _healthy("mysql")
    vendor = {fact: rows for fact, rows in healthy.catalog["vendor"].items() if fact != "unenforcedChecks"}
    source = replace(
        healthy, dialect=dialect, catalog=healthy.catalog | {"vendor": vendor, "server_version_info": version}
    )
    assert _changes(service, [source], [source])["notes"] == []
