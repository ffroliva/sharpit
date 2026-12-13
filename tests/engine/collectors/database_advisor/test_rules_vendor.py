"""Vendor rules over the vendor facts (plan A-dbadv-2 Task 2): hand-made facts, plus leased-server reads.

The leased tests need ``SHARPIT_TEST_POSTGRES_URL`` (``postgresql+psycopg://...``) or ``SHARPIT_TEST_MYSQL_URL``
(``mysql://user:pass@host:port/db``, read with pymysql) whose user may create tables; without them they skip (the
coordinator runs them on leased servers; a skip is ``unverified``).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from typing import Any

import pytest

from sharpit.engine import sqla
from sharpit.engine.collectors.database_advisor import rules_orm, rules_schema, rules_vendor
from sharpit.engine.collectors.database_advisor.catalog import Outcome, Source
from sharpit.engine.masking import Masker
from sharpit.engine.sqla import inspect as sqla_inspect
from sharpit.engine.sqla.inspect import CatalogBounds

PG_URL = os.environ.get("SHARPIT_TEST_POSTGRES_URL", "")
MYSQL_URL = os.environ.get("SHARPIT_TEST_MYSQL_URL", "")
PG_IDS = ("DB-PG-001", "DB-PG-002", "DB-PG-003", "DB-PG-004", "DB-PG-005", "DB-PG-006", "DB-SERVER-001")
MYSQL_IDS = ("DB-SCHEMA-010", "DB-MYSQL-001", "DB-MYSQL-002", "DB-MYSQL-003", "DB-MYSQL-004", "DB-SERVER-008")


def _fact(*rows: dict[str, Any]) -> dict[str, Any]:
    return {"rows": list(rows), "truncated": False}


def _source(dialect: str, **facts: dict[str, Any]) -> Source:
    catalog = {"dialect": dialect, "tables": [], "truncated": False, "complete": True, "vendor": facts}
    return Source("db", dialect, "driver", "AVAILABLE", None, catalog)


def _check(rule_id: str, source: Source) -> Outcome:
    return next(r for r in rules_vendor.RULES if r.definition.id == rule_id).check(source)


def _targets(outcome: Outcome) -> list[str] | str:
    return [target for target, _message, _identity in outcome] if isinstance(outcome, list) else outcome


def _sequence(last: int | None, low: int = 1, high: int = 100, step: int = 1) -> dict[str, Any]:
    return {"seq": "s", "last_value": last, "min_value": low, "max_value": high, "increment_by": step}


def test_unsupported_dialect_skips_vendor_rules() -> None:
    sqlite = Source("db", "sqlite", "pysqlite", "AVAILABLE", None, {"tables": [], "vendor": {}})
    postgres = _source("postgresql")
    mysql_server = _source("mysql")

    assert all(isinstance(rule.check(sqlite), str) for rule in rules_vendor.RULES)
    assert all(isinstance(_check(rule_id, postgres), str) for rule_id in MYSQL_IDS)
    assert all(isinstance(_check(rule_id, mysql_server), str) for rule_id in PG_IDS)


def test_vendor_rules_skip_when_the_vendor_catalog_was_not_read() -> None:
    source = Source("db", "postgresql", "psycopg", "AVAILABLE", None, {"tables": []})

    assert isinstance(_check("DB-PG-005", source), str)


def test_vendor_rule_skips_a_failed_catalog_read() -> None:
    source = _source("postgresql", unlogged={"error": "permission denied for view pg_class"})

    assert isinstance(_check("DB-PG-005", source), str)


def test_truncated_vendor_inventory_is_not_treated_as_complete() -> None:
    # ported: VendorCatalogReaderTests.postgresServerSettingsRespectTheRowBound
    source = _source("mysql", utf8mb3={"rows": [], "truncated": True})

    assert isinstance(_check("DB-MYSQL-002", source), str)


def test_schema_010_invisible_index() -> None:
    source = _source("mysql", invisible=_fact({"tbl": "orders", "idx": "ix_code"}))

    assert _targets(_check("DB-SCHEMA-010", source)) == ["db/orders.ix_code"]


def test_pg_001_invalid_index() -> None:
    source = _source("postgresql", invalidIndexes=_fact({"tbl": "orders", "idx": "ix_code"}))

    assert _targets(_check("DB-PG-001", source)) == ["db/orders.ix_code"]


def test_pg_002_sequence_nearing_exhaustion() -> None:
    source = _source("postgresql", sequences=_fact(_sequence(90)))

    assert _targets(_check("DB-PG-002", source)) == ["db/s"]


def test_pg_002_descending_sequence_nearing_exhaustion() -> None:
    source = _source("postgresql", sequences=_fact(_sequence(-90, low=-100, high=-1, step=-1)))

    assert _targets(_check("DB-PG-002", source)) == ["db/s"]


def test_pg_002_unread_or_young_sequence_is_not_reported() -> None:
    source = _source("postgresql", sequences=_fact(_sequence(None), _sequence(10)))

    assert _check("DB-PG-002", source) == []


def test_pg_003_not_valid_constraint() -> None:
    source = _source("postgresql", notValid=_fact({"tbl": "orders", "name": "orders_total_check"}))

    assert _targets(_check("DB-PG-003", source)) == ["db/orders.orders_total_check"]


def test_pg_003_reports_not_null_constraints_as_not_null() -> None:
    # ported: DatabaseAdvisorVendorRulesTests.postgresUnvalidatedConstraintRuleReportsForeignKeyCheckAndNotNullConstraints  # noqa: E501
    source = _source(
        "postgresql", notValid=_fact({"tbl": "orders", "name": "orders_customer_id_not_null", "type": "n"})
    )

    outcome = _check("DB-PG-003", source)

    assert "not-null constraint" in outcome[0][1]


def test_pg_003_declaration_wording_does_not_claim_new_writes_are_checked() -> None:
    # ported: DatabaseAdvisorVendorRulesTests.postgresValidationDescriptionDoesNotTurnADeclarationIntoProofThatNewWritesAreChecked  # noqa: E501
    rule = next(r for r in rules_vendor.RULES if r.definition.id == "DB-PG-003")
    assert rule.definition.severity == "MEDIUM"
    assert "declaration flags alone do not establish that native enforcement triggers are enabled" in (
        rule.definition.description.lower()
    )
    assert "new rows are checked" not in rule.definition.description.lower()

    expected = (
        (True, "Declaration is ENFORCED. "),
        (False, "Declaration is NOT ENFORCED. "),
        (None, "Declaration enforcement state is unknown. "),
    )
    for enforced, phrase in expected:
        source = _source(
            "postgresql",
            notValid=_fact({"tbl": "t", "name": "fk_parent", "type": "f", "is_enforced": enforced}),
        )
        outcome = _check("DB-PG-003", source)
        assert isinstance(outcome, list)
        assert len(outcome) == 1
        assert phrase in outcome[0][1]
        for forbidden in ("New writes are checked", "new writes are not checked", "new rows are checked", "never been"):
            assert forbidden not in outcome[0][1]
        assert outcome[0][2] == "ds=db|table=t|object=t.fk_parent"


def test_pg_003_not_valid_sql_selects_conenforced_by_version() -> None:
    # ported: DatabaseAdvisorVendorRulesTests.postgresValidationDescriptionDoesNotTurnADeclarationIntoProofThatNewWritesAreChecked  # noqa: E501
    pg17 = type("Dialect", (), {"name": "postgresql", "server_version_info": (17, 0)})()
    pg18 = type("Dialect", (), {"name": "postgresql", "server_version_info": (18, 0)})()
    pg_unknown = type("Dialect", (), {"name": "postgresql", "server_version_info": None})()

    sql17 = rules_vendor._statements(pg17)["notValid"]
    sql18 = rules_vendor._statements(pg18)["notValid"]
    sql_unknown = rules_vendor._statements(pg_unknown)["notValid"]

    assert "true AS is_enforced" in sql17
    assert "conenforced" not in sql17
    assert "con.conenforced AS is_enforced" in sql18
    assert "d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e'" in sql17
    assert "d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e'" in sql18
    assert "NULL::boolean AS is_enforced" in sql_unknown
    assert "conenforced" not in sql_unknown


def test_pg_004_published_table_without_usable_replica_identity() -> None:
    rows = (
        {"tbl": "a", "identity": "d", "has_pk": False, "has_index": False},
        {"tbl": "b", "identity": "d", "has_pk": True, "has_index": False},
        {"tbl": "c", "identity": "n", "has_pk": True, "has_index": False},
        {"tbl": "d", "identity": "i", "has_pk": True, "has_index": False},
        {"tbl": "e", "identity": "f", "has_pk": False, "has_index": False},
    )
    source = _source("postgresql", replicaIdentity=_fact(*rows))

    assert _targets(_check("DB-PG-004", source)) == ["db/a", "db/c", "db/d"]


def test_pg_005_unlogged_table() -> None:
    source = _source("postgresql", unlogged=_fact({"tbl": "cache"}))

    assert _targets(_check("DB-PG-005", source)) == ["db/cache"]


def test_mysql_001_non_transactional_engine() -> None:
    source = _source("mysql", engines=_fact({"tbl": "logs", "engine": "MyISAM"}, {"tbl": "orders", "engine": "InnoDB"}))

    assert _targets(_check("DB-MYSQL-001", source)) == ["db/logs"]


def test_mysql_002_utf8mb3_table_and_column() -> None:
    source = _source("mariadb", utf8mb3=_fact({"tbl": "orders", "col": None}, {"tbl": "users", "col": "name"}))

    assert _targets(_check("DB-MYSQL-002", source)) == ["db/orders", "db/users.name"]


def test_mysql_003_auto_increment_nearing_exhaustion() -> None:
    rows = (
        {"tbl": "a", "col": "id", "column_type": "tinyint", "next_value": 120},
        {"tbl": "b", "col": "id", "column_type": "tinyint unsigned", "next_value": 120},
        {"tbl": "c", "col": "id", "column_type": "bigint unsigned", "next_value": 18000000000000000000},
    )
    source = _source("mysql", autoIncrement=_fact(*rows))

    assert _targets(_check("DB-MYSQL-003", source)) == ["db/a.id", "db/c.id"]


def test_server_001_idle_in_transaction_without_limit() -> None:
    source = _source("postgresql", settings=_fact({"name": "idle_in_transaction_session_timeout", "setting": "0"}))

    assert _targets(_check("DB-SERVER-001", source)) == ["db/idle_in_transaction_session_timeout"]


def test_server_001_unreported_setting_skips() -> None:
    source = _source("postgresql", settings=_fact({"name": "statement_timeout", "setting": "0"}))

    assert isinstance(_check("DB-SERVER-001", source), str)


# --- leased servers (coordinator) -----------------------------------------------------------------------------------


def _read(url: str) -> dict[str, Any]:
    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine(url, pool_size=1, max_overflow=0)
    try:
        return asyncio.run(
            sqla.run_db_read(
                engine,
                lambda c: rules_vendor.read_vendor(c, CatalogBounds(), Masker("MASKED", True, None)),
                5.0,
                read_only=True,
            )
        )
    finally:
        engine.dispose()


def _ddl(url: str, *statements: str) -> None:
    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as conn:
            for statement in statements:
                conn.exec_driver_sql(statement)
    finally:
        engine.dispose()


@pytest.mark.needs_sqlalchemy
@pytest.mark.skipif(not PG_URL, reason="requires a leased PostgreSQL via SHARPIT_TEST_POSTGRES_URL")
def test_pg_vendor_rules_on_a_leased_server() -> None:
    _ddl(PG_URL, "DROP TABLE IF EXISTS sharpit_dbadv2_cache", "DROP TABLE IF EXISTS sharpit_dbadv2_orders",
         "DROP SEQUENCE IF EXISTS sharpit_dbadv2_seq",
         "CREATE UNLOGGED TABLE sharpit_dbadv2_cache (id INTEGER PRIMARY KEY)",
         "CREATE TABLE sharpit_dbadv2_orders (id INTEGER PRIMARY KEY, total INTEGER)",
         "INSERT INTO sharpit_dbadv2_orders VALUES (1, -1)",
         "ALTER TABLE sharpit_dbadv2_orders ADD CONSTRAINT sharpit_dbadv2_total CHECK (total >= 0) NOT VALID",
         "CREATE SEQUENCE sharpit_dbadv2_seq MAXVALUE 100", "SELECT setval('sharpit_dbadv2_seq', 95)")  # fmt: skip
    try:
        found = _read(PG_URL)
        source = _source("postgresql", **found)

        assert [name for name, fact in found.items() if "error" in fact] == []
        assert "db/sharpit_dbadv2_cache" in _targets(_check("DB-PG-005", source))
        assert "db/sharpit_dbadv2_orders.sharpit_dbadv2_total" in _targets(_check("DB-PG-003", source))
        assert "db/sharpit_dbadv2_seq" in _targets(_check("DB-PG-002", source))
        assert "DB-SERVER-002" not in {rule.definition.id for rule in rules_vendor.RULES}  # retired in BootUI 2.5.0
    finally:
        _ddl(PG_URL, "DROP TABLE IF EXISTS sharpit_dbadv2_cache", "DROP TABLE IF EXISTS sharpit_dbadv2_orders",
             "DROP SEQUENCE IF EXISTS sharpit_dbadv2_seq")  # fmt: skip


@pytest.mark.needs_sqlalchemy
@pytest.mark.skipif(not MYSQL_URL, reason="requires a leased MySQL via SHARPIT_TEST_MYSQL_URL")
def test_mysql_vendor_rules_on_a_leased_server() -> None:
    url = MYSQL_URL.replace("mysql://", "mysql+pymysql://", 1)
    _ddl(url, "DROP TABLE IF EXISTS sharpit_dbadv2_logs",
         "CREATE TABLE sharpit_dbadv2_logs (id INTEGER PRIMARY KEY) ENGINE=MyISAM CHARACTER SET utf8mb3")  # fmt: skip
    try:
        found = _read(url)
        source = _source("mysql", **found)

        assert [name for name, fact in found.items() if "error" in fact] == []
        assert "db/sharpit_dbadv2_logs" in _targets(_check("DB-MYSQL-001", source))
        assert "db/sharpit_dbadv2_logs" in _targets(_check("DB-MYSQL-002", source))
    finally:
        _ddl(url, "DROP TABLE IF EXISTS sharpit_dbadv2_logs")


def test_postgres_empty_partitioned_table_is_reported() -> None:
    # ported: DatabaseAdvisorVendorRulesTests.postgresEmptyPartitionedTableRuleFlagsPartitionedParentWithNoAttachedPartitions  # noqa: E501
    source = _source("postgresql", emptyPartitioned=_fact({"tbl": "empty_metrics"}))

    outcome = _check("DB-PG-006", source)
    assert _targets(outcome) == ["db/empty_metrics"]
    assert "empty_metrics" in outcome[0][1]
    assert "no attached partitions in pg_inherits" in outcome[0][1]
    assert "every INSERT into it will fail" in outcome[0][1]

    healthy = _source("postgresql", emptyPartitioned=_fact())
    assert _targets(_check("DB-PG-006", healthy)) == []


def test_postgres_empty_partitioned_table_skips_before_postgres_10() -> None:
    # ported: DatabaseAdvisorVendorRulesTests.postgresEmptyPartitionedTableRuleSkipsBeforePostgres10WithoutCoverageWarning  # noqa: E501
    pg96 = Source(
        "pg",
        "postgresql",
        "driver",
        "AVAILABLE",
        None,
        {"vendor": {"emptyPartitioned": _fact({"tbl": "empty_metrics"})}, "server_version_info": (9, 6)},
    )
    outcome = _check("DB-PG-006", pg96)
    assert isinstance(outcome, str)
    assert "PostgreSQL 10 or later" in outcome


def test_mysql_strict_sql_mode_fires_when_not_strict() -> None:
    # ported: DatabaseAdvisorServerRulesTests.strictSqlModeFiresWhenNeitherStrictTransTablesNorStrictAllTablesIsPresent
    for dialect in ("mysql", "mariadb"):
        empty = Source("ordersDb", dialect, "driver", "AVAILABLE", None, {"server": {"sql_mode": ""}})
        empty_outcome = _check("DB-SERVER-008", empty)
        assert _targets(empty_outcome) == ["ordersDb/sql_mode"]
        assert "ordersDb" in empty_outcome[0][1]
        assert "`sql_mode` is empty" in empty_outcome[0][1]
        assert "STRICT_TRANS_TABLES" in empty_outcome[0][1]

        non_strict = Source(
            "ordersDb",
            dialect,
            "driver",
            "AVAILABLE",
            None,
            {"server": {"sql_mode": "ONLY_FULL_GROUP_BY,NO_ENGINE_SUBSTITUTION"}},
        )
        non_strict_outcome = _check("DB-SERVER-008", non_strict)
        assert _targets(non_strict_outcome) == ["ordersDb/sql_mode"]
        assert "`ONLY_FULL_GROUP_BY,NO_ENGINE_SUBSTITUTION`" in non_strict_outcome[0][1]

        strict_trans = Source(
            "ordersDb",
            dialect,
            "driver",
            "AVAILABLE",
            None,
            {"server": {"sql_mode": "ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES"}},
        )
        assert _targets(_check("DB-SERVER-008", strict_trans)) == []

        strict_all = Source(
            "ordersDb",
            dialect,
            "driver",
            "AVAILABLE",
            None,
            {"server": {"sql_mode": "STRICT_ALL_TABLES"}},
        )
        assert _targets(_check("DB-SERVER-008", strict_all)) == []

    bad_token = Source(
        "ordersDb",
        "mysql",
        "driver",
        "AVAILABLE",
        None,
        {"server": {"sql_mode": "bad token"}},
    )
    outcome_bad = _check("DB-SERVER-008", bad_token)
    assert isinstance(outcome_bad, str)


def test_mysql_strict_sql_mode_rejects_non_ascii_token() -> None:
    source = Source(
        "ordersDb",
        "mysql",
        "driver",
        "AVAILABLE",
        None,
        {"server": {"sql_mode": "STRÍCT_TRANS_TABLES"}},
    )
    outcome = _check("DB-SERVER-008", source)
    assert isinstance(outcome, str)
    assert outcome == "sql_mode contains an invalid token."


def test_mysql_unenforced_check_constraints_is_reported() -> None:
    # ported: DatabaseAdvisorVendorRulesTests.mysqlUnenforcedCheckConstraintRuleReportsNotEnforcedBaseTableChecksAndSkipsMariaDbAndOldMySql  # noqa: E501
    source = Source(
        "ds",
        "mysql",
        "driver",
        "AVAILABLE",
        None,
        {
            "server_version_info": (8, 4, 0),
            "vendor": {
                "unenforcedChecks": _fact({"tbl": "orders", "name": "chk_orders_total"}),
            },
        },
    )
    violation = _check("DB-MYSQL-004", source)
    assert _targets(violation) == ["ds/orders.chk_orders_total"]
    assert "chk_orders_total" in violation[0][1]
    assert "orders" in violation[0][1]
    assert "NOT ENFORCED" in violation[0][1]

    clean = Source(
        "ds",
        "mysql",
        "driver",
        "AVAILABLE",
        None,
        {
            "server_version_info": (8, 4, 0),
            "vendor": {"unenforcedChecks": _fact()},
        },
    )
    assert _targets(_check("DB-MYSQL-004", clean)) == []

    mariadb = Source("maria", "mariadb", "driver", "AVAILABLE", None, {})
    maria_outcome = _check("DB-MYSQL-004", mariadb)
    assert isinstance(maria_outcome, str)
    assert "MariaDB does not support NOT ENFORCED" in maria_outcome

    old_mysql = Source(
        "old",
        "mysql",
        "driver",
        "AVAILABLE",
        None,
        {"server_version_info": (5, 7, 44), "vendor": {}},
    )
    old_outcome = _check("DB-MYSQL-004", old_mysql)
    assert isinstance(old_outcome, str)
    assert "MySQL 8.0.16 or later" in old_outcome


def test_vendor_version_gates_read_dialect_server_version_info_from_inspect_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeInspector:
        @staticmethod
        def get_table_names() -> list[str]:
            return []

    monkeypatch.setattr(
        sqla,
        "sqlalchemy_module",
        lambda: type("SA", (), {"inspect": staticmethod(lambda _c: FakeInspector())})(),
    )

    def inspected_source(dialect_name: str, version: tuple[int, ...], **vendor: dict[str, Any]) -> Source:
        dialect = type("FakeDialect", (), {"name": dialect_name, "driver": "drv", "server_version_info": version})()
        engine = type("FakeEngine", (), {"url": "db://localhost/app"})()
        conn = type(
            "FakeConn",
            (),
            {
                "dialect": dialect,
                "engine": engine,
                "begin_nested": lambda self: contextlib.nullcontext(),
                "exec_driver_sql": lambda self, _sql: type("Res", (), {"fetchmany": lambda self, _n: []})(),
            },
        )()
        found = {**sqla_inspect.catalog(conn, CatalogBounds(), Masker("MASKED", True, None)), "vendor": vendor}
        return Source("db", dialect_name, "drv", "AVAILABLE", None, found)

    pg96 = inspected_source("postgresql", (9, 6), emptyPartitioned=_fact({"tbl": "empty_metrics"}))
    old_server = inspected_source("mysql", (8, 0, 15), unenforcedChecks=_fact({"tbl": "orders", "name": "chk"}))

    assert _check("DB-PG-006", pg96) == "Not applicable: declarative partitioning requires PostgreSQL 10 or later."
    assert _check("DB-MYSQL-004", old_server) == "Not applicable: check constraints require MySQL 8.0.16 or later."


def test_fk_details_sql_selects_conenforced_by_version_and_reads_ri_triggers() -> None:
    # ported: VendorCatalogReaderTests.postgresForeignKeyReadKeepsAnUnknownVersionUnknownAndReportsCatalogFailure
    pg18 = type("Dialect", (), {"name": "postgresql", "server_version_info": (18, 0)})()
    pg13 = type("Dialect", (), {"name": "postgresql", "server_version_info": (13, 0)})()
    pg_unknown = type("Dialect", (), {"name": "postgresql", "server_version_info": None})()

    sql18 = rules_vendor._statements(pg18).get("fkDetails", "")
    sql13 = rules_vendor._statements(pg13).get("fkDetails", "")
    sql_unknown = rules_vendor._statements(pg_unknown).get("fkDetails", "")

    for token in (
        "c.conenforced",
        "g.tgconstraint = c.oid",
        "g.tgtype = 5",
        "g.tgtype = 9",
        "g.tgtype = 17",
        "RI_FKey_check_ins",
        "RI_FKey_check_upd",
        "RI_FKey_noaction_del",
        "RI_FKey_noaction_upd",
        "current_setting('session_replication_role')",
        "('O', 'D', 'R', 'A')",
        "d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e'",
    ):
        assert token in sql18
    assert "true AS declared_enforced" in sql13
    assert "conenforced" not in sql13
    assert "NULL::boolean AS declared_enforced" in sql_unknown
    assert "conenforced" not in sql_unknown
    for sql in (sql18, sql13, sql_unknown):
        assert "%" not in sql


def test_fk_details_reader_records_failure_and_normalizes_trigger_shapes() -> None:
    # ported: VendorCatalogReaderTests.postgresParentActionsKeepTheirOwnActivationWithoutPromotingIncompleteTriggerShapes  # noqa: E501
    dialect = type("Dialect", (), {"name": "postgresql", "driver": "psycopg", "server_version_info": (18, 0)})()

    def base_row(name: str, **overrides: Any) -> dict[str, Any]:
        row: dict[str, Any] = {
            "table_name": "child",
            "constraint_name": name,
            "is_validated": True,
            "declared_enforced": True,
            "ordinary_relations": True,
            "trigger_count": 4,
            "child_insert_count": 1,
            "child_update_count": 1,
            "parent_delete_count": 1,
            "parent_update_count": 1,
            "native_trigger_shape": True,
            "trigger_modes_known": True,
            "triggers_enabled": True,
            "parent_delete_enabled": True,
            "parent_update_enabled": True,
        }
        row.update(overrides)
        return row

    raw_rows = [
        base_row("not_enforced", declared_enforced=False, triggers_enabled=None, trigger_count=0, is_validated=False),
        base_row("extra_trigger", trigger_count=5),
        *(
            base_row(
                f"fk_{delete}_{update}",
                triggers_enabled=False,
                parent_delete_enabled=delete,
                parent_update_enabled=update,
            )
            for delete in (True, False, None)
            for update in (True, False, None)
        ),
        *(
            base_row(col, **{col: None})
            for col in (
                "declared_enforced",
                "ordinary_relations",
                "native_trigger_shape",
                "trigger_modes_known",
                "child_insert_count",
                "child_update_count",
                "parent_delete_count",
                "parent_update_count",
            )
        ),
    ]

    class FakeResult:
        def __init__(self, items: list[dict[str, Any]]) -> None:
            self._items = items

        def keys(self) -> list[str]:
            return list(self._items[0]) if self._items else []

        def fetchmany(self, _n: int) -> list[tuple[Any, ...]]:
            return [tuple(item.values()) for item in self._items]

    conn = type(
        "FakeConn",
        (),
        {
            "dialect": dialect,
            "begin_nested": lambda self: contextlib.nullcontext(),
            "exec_driver_sql": lambda self, sql: FakeResult(raw_rows if "trigger_count" in sql else []),
        },
    )()
    facts = rules_vendor.read_vendor(conn, CatalogBounds(), Masker("MASKED", True, None))
    assert "fkDetails" in facts
    details = facts["fkDetails"]["rows"]
    assert len(details) == len(raw_rows)
    assert details[0]["enforced"] is False
    assert details[0]["deleteActionEnabled"] is False
    assert details[0]["updateActionEnabled"] is False
    assert details[0]["validated"] is False
    assert details[1]["enforced"] is None
    assert details[1]["deleteActionEnabled"] is None
    assert details[1]["updateActionEnabled"] is None

    idx = 2
    for delete in (True, False, None):
        for update in (True, False, None):
            assert details[idx]["enforced"] is False
            assert details[idx]["deleteActionEnabled"] is delete
            assert details[idx]["updateActionEnabled"] is update
            idx += 1

    for detail in details[idx:]:
        assert detail["enforced"] is None
        assert detail["deleteActionEnabled"] is None
        assert detail["updateActionEnabled"] is None

    denied_conn = type(
        "DeniedConn",
        (),
        {
            "dialect": dialect,
            "begin_nested": lambda self: contextlib.nullcontext(),
            "exec_driver_sql": lambda self, _sql: (_ for _ in ()).throw(RuntimeError("permission denied")),
        },
    )()
    denied = rules_vendor.read_vendor(denied_conn, CatalogBounds(), Masker("MASKED", True, None))
    assert "fkDetails" in denied
    assert "permission denied" in denied["fkDetails"]["error"]


def test_postgres_fk_enforcement_requires_its_own_observed_trigger_state() -> None:
    # ported: VendorSchemaMergeTests.postgresForeignKeyEnforcementRequiresItsOwnObservedTriggerState
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")
    hib_007 = next(r for r in rules_orm.RULES if r.definition.id == "DB-HIB-007")

    reg = orm.registry()
    sa.Table("parents", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    child = sa.Table(
        "t",
        reg.metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("a_id", sa.ForeignKey("parents.id")),
    )
    reg.map_imperatively(type("Child", (), {}), child)
    reg.configure()
    orm_facts = rules_orm.facts((reg,))

    fk_named = {
        "name": "fk_item",
        "columns": ["a_id"],
        "referredSchema": None,
        "referredTable": "parents",
        "referredColumns": ["id"],
        "options": {},
    }
    fk_unnamed = {**fk_named, "name": None}
    parents = {
        "schema": None,
        "name": "parents",
        "truncated": False,
        "columns": [{"name": "id", "type": "INTEGER", "nullable": False, "autoincrement": True}],
        "primaryKey": ["id"],
        "foreignKeys": [],
        "indexes": [],
    }

    def run_hib(table_schema: str | None, fk: dict[str, Any], vendor: dict[str, Any]) -> Outcome:
        t = {
            "schema": table_schema,
            "name": "t",
            "truncated": False,
            "columns": [
                {"name": "id", "type": "INTEGER", "nullable": False, "autoincrement": True},
                {"name": "a_id", "type": "INTEGER", "nullable": True, "autoincrement": False},
            ],
            "primaryKey": ["id"],
            "foreignKeys": [fk],
            "indexes": [],
        }
        cat = {
            "dialect": "postgresql",
            "tables": [t, parents],
            "tableCount": 2,
            "truncated": False,
            "complete": True,
            "diagnostics": [],
            "server": {},
            "orm": orm_facts,
            "vendor": vendor,
        }
        return hib_007.check(Source("db", "postgresql", "driver", "AVAILABLE", None, cat))

    # enforced=False with validated=True -> unknown/SKIPPED; enforced=True with validated=False -> PASS
    assert isinstance(
        run_hib(
            None,
            fk_named,
            {
                "fkDetails": _fact(
                    {"schema": None, "table": "t", "constraint": "fk_item", "enforced": False, "validated": True}
                )
            },
        ),
        str,
    )
    assert (
        run_hib(
            None,
            fk_named,
            {
                "fkDetails": _fact(
                    {"schema": None, "table": "t", "constraint": "fk_item", "enforced": True, "validated": False}
                )
            },
        )
        == []
    )
    assert isinstance(
        run_hib(
            None,
            fk_named,
            {
                "fkDetails": _fact(
                    {"schema": None, "table": "t", "constraint": "fk_item", "enforced": None, "validated": False}
                )
            },
        ),
        str,
    )
    assert isinstance(
        run_hib(
            None,
            fk_unnamed,
            {
                "fkDetails": _fact(
                    {"schema": None, "table": "t", "constraint": "fk_item", "enforced": True, "validated": True}
                )
            },
        ),
        str,
    )
    # unproven fkDetails (truncated empty, failed, notValid only, empty vendor) -> SKIPPED
    for unproven in (
        {"fkDetails": {"rows": [], "truncated": True}},
        {"fkDetails": {"error": "permission denied"}},
        {"notValid": _fact()},
        {},
    ):
        assert isinstance(run_hib(None, fk_named, unproven), str)
    # unqualified table schema (None) does not match a schema-qualified detail row ("public")
    assert isinstance(
        run_hib(
            None,
            fk_named,
            {
                "fkDetails": _fact(
                    {"schema": "public", "table": "t", "constraint": "fk_item", "enforced": True, "validated": True}
                )
            },
        ),
        str,
    )


def test_postgres_fk_state_uses_exact_unique_rows_and_never_infers_absent_row() -> None:
    # ported: VendorSchemaMergeTests.postgresForeignKeyStateUsesExactUniqueRowsAndNeverInfersAnAbsentRow
    schema_011 = next(r for r in rules_schema.RULES if r.definition.id == "DB-SCHEMA-011")
    fk = {
        "name": "FK",
        "columns": ["id"],
        "referredSchema": None,
        "referredTable": "parent",
        "referredColumns": ["id"],
        "options": {"ondelete": "SET NULL"},
    }
    table = {
        "schema": "a.b",
        "name": "c",
        "truncated": False,
        "columns": [{"name": "id", "type": "INTEGER", "nullable": False, "autoincrement": False}],
        "primaryKey": [],
        "foreignKeys": [fk],
        "indexes": [],
    }
    match = {
        "schema": "a.b",
        "table": "c",
        "constraint": "FK",
        "enforced": True,
        "validated": False,
        "deleteActionEnabled": True,
        "updateActionEnabled": True,
    }
    for rows in (
        [],
        [{**match, "schema": "a", "table": "b.c"}],
        [{**match, "constraint": "fk"}],
        [match, match],
    ):
        source = Source(
            "db",
            "postgresql",
            "driver",
            "AVAILABLE",
            None,
            {"dialect": "postgresql", "tables": [table], "vendor": {"fkDetails": _fact(*rows)}},
        )
        assert isinstance(schema_011.check(source), str)

    truncated_source = Source(
        "db",
        "postgresql",
        "driver",
        "AVAILABLE",
        None,
        {
            "dialect": "postgresql",
            "tables": [table],
            "vendor": {"fkDetails": {"rows": [match], "truncated": True}},
        },
    )
    assert _targets(schema_011.check(truncated_source)) == ["db/c: FK"]


def _fake_mysql_conn(dialect_name: str, is_mariadb: bool, version: tuple[int, ...], executed: list[str]) -> Any:
    class _Res:
        def __init__(self, sql: str) -> None:
            self._sql = sql

        def keys(self) -> list[str]:
            if "SEQ_IN_INDEX" in self._sql:
                return [
                    "TABLE_NAME",
                    "INDEX_NAME",
                    "SEQ_IN_INDEX",
                    "COLUMN_NAME",
                    "SUB_PART",
                    "COLLATION",
                    "INDEX_TYPE",
                    "NON_UNIQUE",
                    "IGNORED" if is_mariadb else "IS_VISIBLE",
                    "EXPRESSION",
                    "COLUMN_EXTRA",
                ]
            return ["tbl", "engine"]

        def fetchmany(self, _n: int) -> list[tuple[Any, ...]]:
            if "SEQ_IN_INDEX" in self._sql:
                return [
                    ("t", "ix_a", 1, "a", None, "A", "BTREE", 1, "NO" if is_mariadb else "YES", None, ""),
                ]
            return []

    def exec_sql(_self: Any, sql: str) -> _Res:
        executed.append(sql)
        return _Res(sql)

    dialect = type(
        "FakeDialect",
        (),
        {"name": dialect_name, "is_mariadb": is_mariadb, "server_version_info": version},
    )()
    return type("FakeConn", (), {"dialect": dialect, "exec_driver_sql": exec_sql})()


def test_mysql_and_mariadb_read_vendor_collects_index_details() -> None:
    # ported: VendorCatalogReaderTests.mysqlAndMariaDbKeepDistinctVisibilityAndExpressionGates
    for dialect_name, is_mariadb, version in (
        ("mysql", False, (8, 4, 0)),
        ("mariadb", True, (10, 11, 0)),
        ("mysql", False, (5, 7, 44)),
    ):
        executed: list[str] = []
        conn = _fake_mysql_conn(dialect_name, is_mariadb, version, executed)

        found = rules_vendor.read_vendor(conn, CatalogBounds(), Masker("MASKED", True, None))

        index_sql = [s for s in executed if "information_schema.STATISTICS" in s and "SEQ_IN_INDEX" in s]
        assert len(index_sql) == 1
        assert "indexDetails" in found
        assert "error" not in found["indexDetails"]
        assert len(found["indexDetails"]["rows"]) == 1
        sql_text = index_sql[0]
        for col in (
            "TABLE_NAME",
            "INDEX_NAME",
            "SEQ_IN_INDEX",
            "COLUMN_NAME",
            "SUB_PART",
            "COLLATION",
            "INDEX_TYPE",
            "NON_UNIQUE",
        ):
            assert col in sql_text
        if is_mariadb:
            assert "s.IGNORED" in sql_text
            assert "IS_VISIBLE" not in sql_text
            assert "s.EXPRESSION" not in sql_text
        elif version >= (8, 0, 13):
            assert "s.IS_VISIBLE" in sql_text
            assert "s.EXPRESSION" in sql_text
        else:
            assert "s.IS_VISIBLE" not in sql_text
            assert "s.EXPRESSION" not in sql_text


def _pg17(version: tuple[int, ...] | None, *settings: tuple[str, str]) -> Source:
    rows = [{"name": name, "setting": value} for name, value in settings]
    catalog = {
        "dialect": "postgresql",
        "tables": [],
        "truncated": False,
        "complete": True,
        "vendor": {"settings": _fact(*rows)},
        "server_version_info": version,
    }
    return Source("db", "postgresql", "driver", "AVAILABLE", None, catalog)


def test_server_001_positive_transaction_timeout_on_postgres_17_passes() -> None:
    # ported: DatabaseAdvisorServerRulesTests.postgresSettingValuesAreJudgedInTheirOwnUnitAndAtTheirBoundaries
    source = _pg17((17, 0), ("idle_in_transaction_session_timeout", "0"), ("transaction_timeout", "30000"))

    assert _check("DB-SERVER-001", source) == []


def test_server_001_zero_transaction_timeout_on_postgres_17_still_fires() -> None:
    # ported: DatabaseAdvisorServerRulesTests.postgresSettingValuesAreJudgedInTheirOwnUnitAndAtTheirBoundaries
    source = _pg17((17, 0), ("idle_in_transaction_session_timeout", "0"), ("transaction_timeout", "0"))

    assert _targets(_check("DB-SERVER-001", source)) == ["db/idle_in_transaction_session_timeout"]


def test_server_001_transaction_timeout_before_postgres_17_is_ignored() -> None:
    # ported: DatabaseAdvisorServerRulesTests.postgresSettingValuesAreJudgedInTheirOwnUnitAndAtTheirBoundaries
    source = _pg17((16, 4), ("idle_in_transaction_session_timeout", "0"), ("transaction_timeout", "30000"))

    assert _targets(_check("DB-SERVER-001", source)) == ["db/idle_in_transaction_session_timeout"]


@pytest.mark.parametrize("value", ["soon", "-1", ""])
def test_server_001_unreadable_transaction_timeout_on_postgres_17_is_a_gap(value: str) -> None:
    # derived: BootUI reports an unreadable transaction_timeout as a coverage gap, never a guess
    source = _pg17((17, 0), ("idle_in_transaction_session_timeout", "0"), ("transaction_timeout", value))

    assert isinstance(_check("DB-SERVER-001", source), str)


def test_server_001_positive_idle_timeout_passes_without_reading_transaction_timeout() -> None:
    # ported: DatabaseAdvisorServerRulesTests.postgresSettingValuesAreJudgedInTheirOwnUnitAndAtTheirBoundaries
    source = _pg17((17, 0), ("idle_in_transaction_session_timeout", "1"), ("transaction_timeout", "soon"))

    assert _check("DB-SERVER-001", source) == []


def test_server_001_settings_statement_reads_transaction_timeout() -> None:
    # derived: the rule can only judge transaction_timeout when the fixed settings statement selects it
    statement = rules_vendor._PG_SQL["settings"]

    assert "'transaction_timeout'" in statement


def _versioned(dialect: str, version: tuple[int, ...] | None) -> Source:
    catalog = {"dialect": dialect, "tables": [], "truncated": False, "complete": True, "vendor": {}}
    if version is not None:
        catalog["server_version_info"] = version
    return Source("db", dialect, "driver", "AVAILABLE", None, catalog)


@pytest.mark.parametrize(
    ("dialect", "version", "label", "minimum"),
    [
        ("postgresql", (14, 15), "PostgreSQL 14.15", "PostgreSQL 15 (PG 14 reached EOL Nov 2026)"),
        ("postgresql", (9, 6, 24), "PostgreSQL 9.6", "PostgreSQL 15 (PG 14 reached EOL Nov 2026)"),
        ("mysql", (8, 0, 36), "MySQL 8.0", "MySQL 8.4 LTS (8.0 reached EOL Apr 2026)"),
        ("mariadb", (10, 6, 16), "MariaDB 10.6", "MariaDB 10.11 LTS (pre-10.11 reached EOL)"),
    ],
)
def test_server_009_end_of_life_major_is_reported(
    dialect: str, version: tuple[int, ...], label: str, minimum: str
) -> None:
    # ported: DatabaseAdvisorServerRulesTests.endOfLifeServerVersionRuleFlagsUnsupportedVersionsAndDistinguishesMariaDbFromMysql  # noqa: E501
    outcome = _check("DB-SERVER-009", _versioned(dialect, version))

    assert isinstance(outcome, list)
    assert [(target, identity) for target, _text, identity in outcome] == [("db", "ds=db|server=version")]
    assert outcome[0][1] == (
        f"Datasource `db`: {label} is below {minimum}; upgrade or dismiss if covered by extended support or a "
        "compatible managed engine. Evidence: effective."
    )


@pytest.mark.parametrize(
    ("dialect", "version"),
    [("postgresql", (15, 0)), ("postgresql", (17, 2)), ("mysql", (8, 4, 0)), ("mysql", (9, 1, 0)),
     ("mariadb", (10, 11, 2)), ("mariadb", (11, 4, 1))],
)  # fmt: skip
def test_server_009_supported_major_passes(dialect: str, version: tuple[int, ...]) -> None:
    # ported: DatabaseAdvisorServerRulesTests.endOfLifeServerVersionRuleFlagsUnsupportedVersionsAndDistinguishesMariaDbFromMysql  # noqa: E501
    assert _check("DB-SERVER-009", _versioned(dialect, version)) == []


@pytest.mark.parametrize(("version", "shown"), [((10, 6, 14), "10.6"), ((5, 5, 68), "5.5")])
def test_server_009_mariadb_behind_a_mysql_url_is_judged_as_mariadb(
    monkeypatch: pytest.MonkeyPatch, version: tuple[int, ...], shown: str
) -> None:
    # ported: DatabaseAdvisorServerRulesTests.endOfLifeServerVersionRuleFlagsUnsupportedVersionsAndDistinguishesMariaDbFromMysql  # noqa: E501
    # SQLAlchemy keeps the dialect name "mysql" for a mysql+driver URL to MariaDB and sets is_mariadb
    class FakeInspector:
        @staticmethod
        def get_table_names() -> list[str]:
            return []

    fake_sa = type("SA", (), {"inspect": staticmethod(lambda _c: FakeInspector())})()
    monkeypatch.setattr(sqla, "sqlalchemy_module", lambda: fake_sa)
    attributes = {"name": "mysql", "driver": "pymysql", "server_version_info": version, "is_mariadb": True}
    conn = type(
        "FakeConn",
        (),
        {
            "dialect": type("FakeDialect", (), attributes)(),
            "engine": type("FakeEngine", (), {"url": "db://localhost/app"})(),
            "begin_nested": lambda self: contextlib.nullcontext(),
            "exec_driver_sql": lambda self, _sql: type("Res", (), {"fetchmany": lambda self, _n: []})(),
        },
    )()
    found = sqla_inspect.catalog(conn, CatalogBounds(), Masker("MASKED", True, None))

    outcome = _check("DB-SERVER-009", Source("db", "mysql", "pymysql", "AVAILABLE", None, found))

    assert isinstance(outcome, list)
    assert [text.split(";")[0] for _target, text, _identity in outcome] == [
        f"Datasource `db`: MariaDB {shown} is below MariaDB 10.11 LTS (pre-10.11 reached EOL)"
    ]


@pytest.mark.parametrize("dialect", ["sqlite", "oracle"])
def test_server_009_other_dialects_are_not_judged(dialect: str) -> None:
    # derived: sharpit reads no SQLite or Oracle server version; BootUI judges Oracle below 19c (deviation row)
    assert isinstance(_check("DB-SERVER-009", _versioned(dialect, (3, 40))), str)


@pytest.mark.parametrize("dialect", ["postgresql", "mysql", "mariadb"])
def test_server_009_unknown_version_is_a_gap(dialect: str) -> None:
    # derived: BootUI reports an undetermined server version as a coverage gap, never a pass
    assert isinstance(_check("DB-SERVER-009", _versioned(dialect, None)), str)


@pytest.mark.parametrize(
    ("dialect", "version", "gap"),
    [
        ("mysql", (8,), "The MySQL minor version could not be determined, so 8.0 vs 8.4 LTS cannot be distinguished."),
        (
            "mariadb",
            (10,),
            "The MariaDB minor version could not be determined, so pre-10.11 EOL status cannot be evaluated.",
        ),
    ],
)
def test_server_009_unknown_minor_is_a_gap(dialect: str, version: tuple[int, ...], gap: str) -> None:
    # ported: DatabaseAdvisorServerRulesTests.endOfLifeServerVersionRuleFlagsUnsupportedVersionsAndDistinguishesMariaDbFromMysql  # noqa: E501
    assert _check("DB-SERVER-009", _versioned(dialect, version)) == gap
