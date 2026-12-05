"""Schema rules DB-SCHEMA-001..007 over the catalog dicts ``sqla.inspect.catalog`` returns (plan A-dbadv-1 Task 3)."""

from __future__ import annotations

import contextlib
from typing import Any

import pytest

from sharpit.engine import sqla
from sharpit.engine.collectors.database_advisor import rules_schema
from sharpit.engine.collectors.database_advisor.catalog import Outcome, Source
from sharpit.engine.masking import Masker
from sharpit.engine.sqla import inspect as sqla_inspect


def _column(
    name: str, type_: str = "INTEGER", *, autoincrement: bool = False, nullable: bool | None = True
) -> dict[str, Any]:
    return {"name": name, "type": type_, "nullable": nullable, "autoincrement": autoincrement}


def _index(
    name: str,
    *columns: str | None,
    unique: bool = False,
    column_sorting: dict[str, Any] | None = None,
    **options: str,
) -> dict[str, Any]:
    index: dict[str, Any] = {"name": name, "columns": list(columns), "unique": unique, "options": options}
    if column_sorting is not None:
        index["column_sorting"] = column_sorting
    return index


def _fk(name: str | None, columns: list[str], table: str, referred: list[str], **options: str) -> dict[str, Any]:
    return {"name": name, "columns": columns, "referredSchema": None, "referredTable": table,
            "referredColumns": referred, "options": options}  # fmt: skip


def _table(name: str, *columns: dict[str, Any], pk: tuple[str, ...] = ("id",), fks: tuple[dict[str, Any], ...] = (),
           indexes: tuple[dict[str, Any], ...] = (), truncated: bool = False,
           pk_name: str | None = None) -> dict[str, Any]:  # fmt: skip
    return {"schema": None, "name": name, "truncated": truncated, "primaryKeyName": pk_name,
            "columns": list(columns) or [_column("id")],
            "primaryKey": list(pk), "foreignKeys": list(fks), "indexes": list(indexes)}  # fmt: skip


def _source(*tables: dict[str, Any], status: str = "AVAILABLE", dialect: str = "sqlite") -> Source:
    catalog = {"dialect": dialect, "tables": list(tables), "tableCount": len(tables), "truncated": False,
               "complete": True, "diagnostics": [], "server": {}}  # fmt: skip
    return Source("db", dialect, "driver", status, None, catalog if status != "FAILED" else {})


def _check(rule_id: str, source: Source) -> Outcome:
    rule = next(r for r in rules_schema.RULES if r.definition.id == rule_id)
    return rule.check(source)


def _targets(outcome: Outcome) -> list[str] | str:
    return [target for target, _message, _identity in outcome] if isinstance(outcome, list) else outcome


PARENT = _table("orders", _column("id"), _column("code", "VARCHAR(20)"))


def test_missing_primary_key_is_reported() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.missingPrimaryKeyIsAnObservedStructuralReview
    source = _source(PARENT, _table("audit_log", _column("at"), pk=()))

    assert _targets(_check("DB-SCHEMA-001", source)) == ["db/audit_log"]


def test_migration_bookkeeping_table_is_not_a_missing_primary_key() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.exclusionsAndUnreadKeysAreSkippedRatherThanPassed
    source = _source(_table("flyway_schema_history", _column("version"), pk=()))

    assert _targets(_check("DB-SCHEMA-001", source)) == []


def test_unread_datasource_is_skipped_rather_than_passed() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.noEligibleTargetsNeverPassesAnyGenericRule
    outcomes = [rule.check(_source(status="FAILED")) for rule in rules_schema.RULES]

    assert [isinstance(o, str) for o in outcomes] == [True] * len(rules_schema.RULES)


def test_foreign_key_without_leading_index_is_reported() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.incompleteLeadingSetPromptsReviewWithoutPredictingScans
    child = _table("lines", _column("id"), _column("order_id"), fks=(_fk("fk_order", ["order_id"], "orders", ["id"]),))

    assert _targets(_check("DB-SCHEMA-002", _source(PARENT, child))) == ["db/lines(order_id)"]


def test_foreign_key_access_path_accepts_leading_columns_in_either_order() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.foreignKeyAccessPathAcceptsAllLeadingColumnsInEitherOrderAndTrailingExpression  # noqa: E501
    fk = _fk("fk_pair", ["a", "b"], "orders", ["id", "code"])
    child = _table(
        "lines", _column("id"), _column("a"), _column("b"), fks=(fk,), indexes=(_index("ix", "b", "a", None),)
    )

    assert _targets(_check("DB-SCHEMA-002", _source(PARENT, child))) == []


def test_truncated_index_inventory_cannot_prove_an_absent_access_path() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.prefixPartialUnknownAndTruncatedIndexesCannotProveAnAbsentAccessPath
    fk = _fk("fk_order", ["order_id"], "orders", ["id"])
    child = _table("lines", _column("id"), _column("order_id"), fks=(fk,), truncated=True)

    assert _targets(_check("DB-SCHEMA-002", _source(PARENT, child))) == []


def test_exact_duplicate_indexes_are_one_pair() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.onlyExactKnownIndexDefinitionsAreDuplicateCandidates
    table = _table("orders", _column("id"), _column("code"), indexes=(
        _index("ix_b", "code"), _index("ix_a", "code"), _index("ix_prefix", "code", "id")))  # fmt: skip

    assert _targets(_check("DB-SCHEMA-003", _source(table))) == ["db/orders: ix_a, ix_b"]


def test_expression_or_differently_configured_indexes_are_not_duplicates() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.orderingCollationAndUnknownExpressionsDoNotProveEquivalence
    table = _table("orders", _column("id"), _column("code"), indexes=(
        _index("ix_expr_1", None), _index("ix_expr_2", None),
        _index("ix_hash", "code", postgresql_using="hash"), _index("ix_btree", "code")))  # fmt: skip

    assert _targets(_check("DB-SCHEMA-003", _source(table))) == []


def test_foreign_key_type_mismatch_uses_the_referenced_column() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.domainNarrowingUsesTheActualAlternateReferencedColumn
    fk = _fk("fk_code", ["order_code"], "orders", ["code"])
    child = _table("lines", _column("id"), _column("order_code", "VARCHAR(10)"), fks=(fk,))

    assert _targets(_check("DB-SCHEMA-004", _source(PARENT, child))) == ["db/lines.order_code"]


def test_postgresql_serial_aliases_match_their_integer_types():
    # ported: DatabaseAdvisorSchemaRulesTests.postgresSerialTypesAndUnboundedSentinelsAreComparedAccurately
    parent = _table("orders", _column("id", "INTEGER"))
    child = _table(
        "lines",
        _column("order_id", "SERIAL"),
        pk=(),
        fks=(_fk("fk_order", ["order_id"], "orders", ["id"]),),
    )

    assert _targets(_check("DB-SCHEMA-004", _source(parent, child, dialect="postgresql"))) == []


def test_identical_declarations_are_not_a_type_mismatch() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.onlyIdenticalFullyReportedDeclarationsMakeUnmodeledFamiliesComparable
    fk = _fk("fk_code", ["order_code"], "orders", ["code"])
    child = _table("lines", _column("id"), _column("order_code", "varchar(20)"), fks=(fk,))

    assert _targets(_check("DB-SCHEMA-004", _source(PARENT, child))) == []


def test_unique_index_on_the_primary_key_columns_is_reported() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.primaryKeyBackingIndexIsNeverGuessedFromItsNameOrColumns
    table = _table("orders", _column("id"), _column("code"), pk_name="pk_orders", indexes=(
        _index("pk_orders", "id", unique=True), _index("uq_id", "id", unique=True),
        _index("uq_code", "code", unique=True), _index("ix_id", "id")))  # fmt: skip

    assert _targets(_check("DB-SCHEMA-005", _source(table))) == ["db/orders.uq_id"]


def test_duplicate_foreign_keys_need_identical_pairs_and_actions() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.foreignKeyDuplicateRequiresKnownMatchingActionsAndExactPairedIdentity
    fks = (
        _fk("fk_b", ["order_id"], "orders", ["id"]),
        _fk("fk_a", ["order_id"], "orders", ["id"]),
        _fk("fk_cascade", ["order_id"], "orders", ["id"], ondelete="CASCADE"),
    )
    child = _table("lines", _column("id"), _column("order_id"), fks=fks)

    assert _targets(_check("DB-SCHEMA-006", _source(PARENT, child))) == ["db/lines: fk_a, fk_b"]


def test_generated_small_key_is_reported() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.generatedSmallKeyReportsBoundsNotLifetimeRows
    tiny = _table("tiny", _column("id", "SMALLINT", autoincrement=True))
    plain = _table("plain", _column("id", "SMALLINT"))
    wide = _table("wide", _column("id", "BIGINT", autoincrement=True))

    assert _targets(_check("DB-SCHEMA-007", _source(tiny, plain, wide))) == ["db/tiny.id"]


def test_generated_postgresql_serial_aliases_use_their_integer_width() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.generatedSmallKeyReportsBoundsNotLifetimeRows
    small = _table("small", _column("id", "serial2", autoincrement=True))
    regular = _table("regular", _column("id", "serial4", autoincrement=True))
    large = _table("large", _column("id", "serial8", autoincrement=True))

    assert _targets(_check("DB-SCHEMA-007", _source(small, regular, large))) == ["db/small.id"]


def test_finding_identity_never_holds_a_value() -> None:
    # ported: DatabaseFindingIdentityTests (identities name the physical object, never a message or value)
    outcome = _check("DB-SCHEMA-001", _source(_table("audit_log", _column("at"), pk=())))

    assert [identity for _target, _message, identity in outcome] == ["ds=db|table=audit_log"]


@pytest.mark.needs_sqlalchemy
def test_duplicate_unique_index_on_a_real_sqlite_primary_key_is_reported() -> None:
    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE orders (id TEXT PRIMARY KEY, code TEXT)")
        conn.exec_driver_sql("CREATE UNIQUE INDEX uq_id ON orders (id)")
        conn.exec_driver_sql("CREATE UNIQUE INDEX uq_code ON orders (code)")
        catalog = sqla_inspect.catalog(conn, sqla_inspect.CatalogBounds(), Masker("MASKED", True, None))

    assert _targets(_check("DB-SCHEMA-005", Source("db", "sqlite", "pysqlite", "AVAILABLE", None, catalog))) == [
        "db/orders.uq_id"
    ]


def test_set_null_on_not_null_single_or_all_composite_columns_is_reported() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.setNullOnNotNullSingleOrAllCompositeColumnsIsHighSeverityViolation
    on_delete_set_null = _fk("fk_orders_customer", ["customer_id"], "customers", ["id"], ondelete="SET NULL")
    orders = _table("orders", _column("customer_id", "BIGINT", nullable=False), fks=(on_delete_set_null,))
    source = _source(orders)
    outcome = _check("DB-SCHEMA-011", source)
    assert _targets(outcome) == ["db/orders: fk_orders_customer"]
    assert "fk_orders_customer" in outcome[0][1]
    assert "ON DELETE SET NULL" in outcome[0][1]
    assert "column customer_id is NOT NULL" in outcome[0][1]

    composite_both_not_null = _fk(
        "fk_lines_parent",
        ["tenant_id", "parent_id"],
        "parents",
        ["tenant_id", "id"],
        ondelete="SET NULL",
        onupdate="SET NULL",
    )
    all_not_null = _table(
        "order_lines",
        _column("tenant_id", "BIGINT", nullable=False),
        _column("parent_id", "BIGINT", nullable=False),
        fks=(composite_both_not_null,),
    )
    composite_outcome = _check("DB-SCHEMA-011", _source(all_not_null))
    assert _targets(composite_outcome) == ["db/order_lines: fk_lines_parent"]
    assert "ON DELETE SET NULL and ON UPDATE SET NULL" in composite_outcome[0][1]
    assert "all referencing columns [tenant_id, parent_id] are NOT NULL" in composite_outcome[0][1]


def test_set_null_passes_when_any_referencing_column_is_nullable_or_action_is_not_set_null() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.setNullPassesWhenAnyReferencingColumnIsNullableOrActionIsNotSetNull
    composite_subset = _fk(
        "fk_lines_parent",
        ["tenant_id", "parent_id"],
        "parents",
        ["tenant_id", "id"],
        ondelete="SET NULL",
        onupdate="NO ACTION",
    )
    subset_nullable = _table(
        "order_lines",
        _column("tenant_id", "BIGINT", nullable=False),
        _column("parent_id", "BIGINT", nullable=True),
        fks=(composite_subset,),
    )
    assert _targets(_check("DB-SCHEMA-011", _source(subset_nullable))) == []

    cascade = _table(
        "orders",
        _column("customer_id", "BIGINT", nullable=False),
        fks=(_fk("fk_cascade", ["customer_id"], "customers", ["id"], ondelete="CASCADE"),),
    )
    assert _targets(_check("DB-SCHEMA-011", _source(cascade))) == []


def test_set_null_skips_disabled_foreign_keys() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.setNullSkipsDisabledForeignKeysAndUnknownNullabilityOrActions
    disabled_fk = _fk("fk_disabled", ["customer_id"], "customers", ["id"], ondelete="SET NULL", enforced="NO")
    disabled_table = _table(
        "orders",
        _column("customer_id", "BIGINT", nullable=False),
        fks=(disabled_fk,),
    )
    assert _targets(_check("DB-SCHEMA-011", _source(disabled_table))) == []


def test_set_null_reports_unknown_referencing_column_nullability_as_a_gap() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.setNullSkipsDisabledForeignKeysAndUnknownNullabilityOrActions
    unknown_column = _table(
        "orders",
        _column("customer_id", "BIGINT", nullable=None),
        fks=(_fk("fk_unknown", ["customer_id"], "customers", ["id"], ondelete="SET NULL"),),
    )
    outcome = _check("DB-SCHEMA-011", _source(unknown_column))
    assert isinstance(outcome, str)
    assert outcome == "orders: referencing column nullability is unknown."


def test_index_direction_prevents_false_duplicate_and_preserves_exact_duplicate() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.onlyExactKnownIndexDefinitionsAreDuplicateCandidates
    table = _table(
        "orders",
        _column("id"),
        _column("code"),
        indexes=(
            _index("ix_asc", "code"),
            _index("ix_desc", "code", column_sorting={"code": ("desc", "nulls_last")}),
            _index("ix_desc_same", "code", column_sorting={"code": ("desc", "nulls_last")}),
            _index("uq_desc", "id", unique=True, column_sorting={"id": ("desc", "nulls_last")}),
            _index("uq_exact", "id", unique=True),
        ),
    )
    source = _source(table, dialect="postgresql")

    assert _targets(_check("DB-SCHEMA-003", source)) == ["db/orders: ix_desc, ix_desc_same"]
    assert _targets(_check("DB-SCHEMA-005", source)) == ["db/orders.uq_exact"]


def test_catalog_carries_column_sorting_into_duplicate_index_comparison(monkeypatch: pytest.MonkeyPatch) -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.onlyExactKnownIndexDefinitionsAreDuplicateCandidates
    int_type = type("FakeType", (), {"compile": lambda self, dialect=None: "INTEGER"})()

    class FakeInspector:
        @staticmethod
        def get_table_names() -> list[str]:
            return ["orders"]

        @staticmethod
        def get_columns(_name: str) -> list[dict[str, Any]]:
            return [
                {"name": "id", "type": int_type, "nullable": False},
                {"name": "a", "type": int_type, "nullable": True},
            ]

        @staticmethod
        def get_pk_constraint(_name: str) -> dict[str, Any]:
            return {"constrained_columns": ["id"], "name": "pk_orders"}

        @staticmethod
        def get_foreign_keys(_name: str) -> list[dict[str, Any]]:
            return []

        @staticmethod
        def get_indexes(_name: str) -> list[dict[str, Any]]:
            return [
                {"name": "ix_asc", "column_names": ["a"], "unique": False, "dialect_options": {}},
                {
                    "name": "ix_desc",
                    "column_names": ["a"],
                    "unique": False,
                    "column_sorting": {"a": ("desc", "nulls_last")},
                    "dialect_options": {},
                },
                {
                    "name": "ix_desc_same",
                    "column_names": ["a"],
                    "unique": False,
                    "column_sorting": {"a": ("desc", "nulls_last")},
                    "dialect_options": {},
                },
                {
                    "name": "uq_desc",
                    "column_names": ["id"],
                    "unique": True,
                    "column_sorting": {"id": ("desc", "nulls_last")},
                    "dialect_options": {},
                },
                {"name": "uq_exact", "column_names": ["id"], "unique": True, "dialect_options": {}},
            ]

    monkeypatch.setattr(
        sqla,
        "sqlalchemy_module",
        lambda: type("SA", (), {"inspect": staticmethod(lambda _c: FakeInspector())})(),
    )
    dialect = type("FakeDialect", (), {"name": "postgresql", "driver": "psycopg", "server_version_info": (16, 0)})()
    engine = type("FakeEngine", (), {"url": "postgresql://localhost/app"})()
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
    catalog = sqla_inspect.catalog(conn, sqla_inspect.CatalogBounds(), Masker("MASKED", True, None))
    source = Source("db", "postgresql", "psycopg", "AVAILABLE", None, catalog)

    assert _targets(_check("DB-SCHEMA-003", source)) == ["db/orders: ix_desc, ix_desc_same"]
    assert _targets(_check("DB-SCHEMA-005", source)) == ["db/orders.uq_exact"]


def _mysql_source(
    dialect: str,
    *tables: dict[str, Any],
    engines: list[dict[str, Any]] | dict[str, Any] | None = None,
    index_details: list[dict[str, Any]] | dict[str, Any] | None = None,
) -> Source:
    vendor: dict[str, Any] = {}
    if engines is not None:
        vendor["engines"] = engines if isinstance(engines, dict) else {"rows": engines, "truncated": False}
    if index_details is not None:
        vendor["indexDetails"] = (
            index_details if isinstance(index_details, dict) else {"rows": index_details, "truncated": False}
        )
    catalog = {
        "dialect": dialect,
        "tables": list(tables),
        "tableCount": len(tables),
        "truncated": False,
        "complete": True,
        "diagnostics": [],
        "server": {},
        "vendor": vendor,
    }
    return Source("db", dialect, "driver", "AVAILABLE", None, catalog)


def _stat_row(
    table: str,
    index: str,
    seq: int,
    column: str | None,
    *,
    collation: str | None = "A",
    unique: bool = False,
    index_type: str | None = "BTREE",
    sub_part: int | None = None,
    visible: bool | None = True,
    dialect: str = "mysql",
    expression: str | None = None,
    column_extra: str | None = "",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "TABLE_NAME": table,
        "INDEX_NAME": index,
        "SEQ_IN_INDEX": seq,
        "COLUMN_NAME": column,
        "SUB_PART": sub_part,
        "COLLATION": collation,
        "INDEX_TYPE": index_type,
        "NON_UNIQUE": 0 if unique else 1,
        "EXPRESSION": expression,
        "COLUMN_EXTRA": column_extra,
    }
    vis_value = (
        None
        if visible is None
        else ("NO" if visible else "YES")
        if dialect == "mariadb"
        else ("YES" if visible else "NO")
    )
    row["IGNORED" if dialect == "mariadb" else "IS_VISIBLE"] = vis_value
    return row


def test_mysql_comparison_preserves_key_order_direction_uniqueness_and_visibility() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.mysqlComparisonPreservesKeyOrderDirectionUniquenessAndVisibility
    indexes = (
        _index("first", "a", "b"),
        _index("reordered", "b", "a"),
        _index("descending", "a", "b"),
        _index("longer", "a", "b", "c"),
        _index("unique", "a", "b", unique=True),
        _index("invisible", "a", "b"),
    )
    table = _table(
        "t", _column("a", "VARCHAR(20)"), _column("b", "VARCHAR(20)"), _column("c", "VARCHAR(20)"), indexes=indexes
    )
    for dialect in ("mysql", "mariadb"):
        rows: list[dict[str, Any]] = []
        for ix in indexes:
            for pos, col in enumerate(ix["columns"], start=1):
                rows.append(
                    _stat_row(
                        "t",
                        ix["name"],
                        pos,
                        col,
                        collation="D" if ix["name"] == "descending" and pos == 2 else "A",
                        unique=ix["unique"],
                        visible=ix["name"] != "invisible",
                        dialect=dialect,
                    )
                )
        source = _mysql_source(dialect, table, engines=[{"tbl": "t", "engine": "InnoDB"}], index_details=rows)
        assert _targets(_check("DB-SCHEMA-003", source)) == []


def test_mysql_and_mariadb_exact_duplicates_and_primary_key_overlap() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.mysqlAndMariaDbCatalogDefinitionsEnableExactDuplicatesAndProvenPrimaryKeyOverlap  # noqa: E501
    indexes = (
        _index("uq_id", "id", unique=True),
        _index("uq_desc", "id", unique=True),
        _index("uq_invisible", "id", unique=True),
        _index("first", "a", "b"),
        _index("same", "a", "b"),
    )
    table = _table(
        "t",
        _column("id", "BIGINT", nullable=False),
        _column("a", "VARCHAR(20)"),
        _column("b", "VARCHAR(20)"),
        pk=("id",),
        pk_name="PRIMARY",
        indexes=indexes,
    )
    for dialect in ("mysql", "mariadb"):
        rows = [
            _stat_row("t", "PRIMARY", 1, "id", collation="A", unique=True, dialect=dialect),
            _stat_row("t", "uq_id", 1, "id", collation="A", unique=True, dialect=dialect),
            _stat_row("t", "uq_desc", 1, "id", collation="D", unique=True, dialect=dialect),
            _stat_row("t", "uq_invisible", 1, "id", collation="A", unique=True, visible=False, dialect=dialect),
            _stat_row("t", "first", 1, "a", collation="A", dialect=dialect),
            _stat_row("t", "first", 2, "b", collation="D", dialect=dialect),
            _stat_row("t", "same", 1, "a", collation="A", dialect=dialect),
            _stat_row("t", "same", 2, "b", collation="D", dialect=dialect),
        ]
        source = _mysql_source(dialect, table, engines=[{"tbl": "t", "engine": "InnoDB"}], index_details=rows)

        duplicates = _check("DB-SCHEMA-003", source)
        assert _targets(duplicates) == ["db/t: first, same"]
        assert isinstance(duplicates, list)
        assert "first" in duplicates[0][1]
        assert "same" in duplicates[0][1]

        primary = _check("DB-SCHEMA-005", source)
        assert _targets(primary) == ["db/t.uq_id"]
        assert isinstance(primary, list)
        assert "uq_id" in primary[0][1]
        assert "PRIMARY" in primary[0][1]


def test_mysql_unknown_pairs_skip_unless_another_pair_is_confirmed() -> None:
    # ported: VendorSchemaMergeTests.mysqlComparisonRequiresEveryOrdinaryKeyFactRatherThanJdbcTypeOrAbsentFilter
    # ported: VendorSchemaMergeTests.mysqlContradictoryJdbcDirectionCannotProveAnExactDuplicate
    # ported: VendorSchemaMergeTests.unknownOrUnmodelledStorageDoesNotPromoteComparisonOrEraseKnownAccessPaths
    cols = (_column("id"), _column("a", "VARCHAR(50)"), _column("b", "VARCHAR(50)"))
    cases = (
        (
            "prefix",
            _table("t", *cols, indexes=(_index("p1", "a"), _index("p2", "a"))),
            [{"tbl": "t", "engine": "InnoDB"}],
            [_stat_row("t", "p1", 1, "a", sub_part=10), _stat_row("t", "p2", 1, "a", sub_part=10)],
        ),
        (
            "non-btree",
            _table("t", *cols, indexes=(_index("h1", "a"), _index("h2", "a"))),
            [{"tbl": "t", "engine": "InnoDB"}],
            [_stat_row("t", "h1", 1, "a", index_type="HASH"), _stat_row("t", "h2", 1, "a", index_type="HASH")],
        ),
        (
            "non-innodb",
            _table("t", *cols, indexes=(_index("m1", "a"), _index("m2", "a"))),
            [{"tbl": "t", "engine": "MyISAM"}],
            [_stat_row("t", "m1", 1, "a"), _stat_row("t", "m2", 1, "a")],
        ),
        (
            "unreadable-visibility",
            _table("t", *cols, indexes=(_index("v1", "a"), _index("v2", "a"))),
            [{"tbl": "t", "engine": "InnoDB"}],
            [_stat_row("t", "v1", 1, "a", visible=None), _stat_row("t", "v2", 1, "a", visible=None)],
        ),
        (
            "contradictory-direction",
            _table(
                "t",
                *cols,
                indexes=(
                    _index("c1", "a", column_sorting={"a": ("desc",)}),
                    _index("c2", "a", column_sorting={"a": ("desc",)}),
                ),
            ),
            [{"tbl": "t", "engine": "InnoDB"}],
            [_stat_row("t", "c1", 1, "a", collation="A"), _stat_row("t", "c2", 1, "a", collation="A")],
        ),
    )
    for label, table, engines, rows in cases:
        skipped = _check("DB-SCHEMA-003", _mysql_source("mysql", table, engines=engines, index_details=rows))
        assert isinstance(skipped, str), label

        confirmed = _table("t2", *cols, indexes=(_index("first", "b"), _index("same", "b")))
        confirmed_rows = [_stat_row("t2", "first", 1, "b"), _stat_row("t2", "same", 1, "b")]
        with_confirmed = _mysql_source(
            "mysql",
            table,
            confirmed,
            engines=[*engines, {"tbl": "t2", "engine": "InnoDB"}],
            index_details=[*rows, *confirmed_rows],
        )
        assert _targets(_check("DB-SCHEMA-003", with_confirmed)) == ["db/t2: first, same"], label


def test_mariadb_potential_temporal_unique_semantics_stay_unknown() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.mariaDbPotentialTemporalUniqueSemanticsStayUnknownRatherThanOrdinaryDuplicates  # noqa: E501
    table = _table(
        "t",
        _column("start", "DATE"),
        _column("end", "DATE"),
        indexes=(_index("first", "start", "end", unique=True), _index("same", "start", "end", unique=True)),
    )
    rows = [
        _stat_row("t", "first", 1, "start", unique=True, dialect="mariadb"),
        _stat_row("t", "first", 2, "end", unique=True, dialect="mariadb"),
        _stat_row("t", "same", 1, "start", unique=True, dialect="mariadb"),
        _stat_row("t", "same", 2, "end", unique=True, dialect="mariadb"),
    ]
    maria_source = _mysql_source("mariadb", table, engines=[{"tbl": "t", "engine": "InnoDB"}], index_details=rows)
    assert isinstance(_check("DB-SCHEMA-003", maria_source), str)

    mysql_rows = [{k: v for k, v in r.items() if k != "IGNORED"} | {"IS_VISIBLE": "YES"} for r in rows]
    mysql_source = _mysql_source("mysql", table, engines=[{"tbl": "t", "engine": "InnoDB"}], index_details=mysql_rows)
    assert _targets(_check("DB-SCHEMA-003", mysql_source)) == ["db/t: first, same"]


def test_mysql_mixed_schema_coverage_stays_unknown_without_hiding_findings() -> None:
    # ported: DatabaseAdvisorSchemaRulesTests.duplicateIndexStatusKeepsMixedSchemaCoverageUnknownWithoutHidingKnownFindings  # noqa: E501
    unknown_tbl = _table(
        "unknown_tbl",
        _column("a", "VARCHAR(20)"),
        indexes=(_index("unread_a", "a"), _index("unread_b", "a")),
    )
    unknown_rows = [
        _stat_row("unknown_tbl", "unread_a", 1, "a", visible=None),
        _stat_row("unknown_tbl", "unread_b", 1, "a", visible=None),
    ]
    for duplicate in (False, True):
        known_tbl = _table(
            "known_tbl",
            _column("a", "VARCHAR(20)"),
            _column("b", "VARCHAR(20)"),
            indexes=(_index("first", "a"), _index("second", "a" if duplicate else "b")),
        )
        known_rows = [
            _stat_row("known_tbl", "first", 1, "a"),
            _stat_row("known_tbl", "second", 1, "a" if duplicate else "b"),
        ]
        engines = [{"tbl": "unknown_tbl", "engine": "InnoDB"}, {"tbl": "known_tbl", "engine": "InnoDB"}]
        for tables in ((unknown_tbl, known_tbl), (known_tbl, unknown_tbl)):
            outcome = _check(
                "DB-SCHEMA-003",
                _mysql_source("mysql", *tables, engines=engines, index_details=[*unknown_rows, *known_rows]),
            )
            if duplicate:
                assert _targets(outcome) == ["db/known_tbl: first, second"]
            else:
                assert isinstance(outcome, str)
