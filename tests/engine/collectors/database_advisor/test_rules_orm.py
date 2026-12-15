"""ORM mapping rules DB-HIB-* over ``install(models=...)`` and the catalog dicts (plan A-dbadv-2 Task 1).

The declared side is real SQLAlchemy models read through ``rules_orm.facts``; the observed side is hand-made catalog
dicts in ``sqla.inspect.catalog``'s shape.
"""

from __future__ import annotations

import enum
import gc
from collections.abc import Iterator
from typing import Any

import pytest

from sharpit.engine.advisors.findings import AdvisorRun
from sharpit.engine.collectors.database_advisor import report, rules_orm
from sharpit.engine.collectors.database_advisor.catalog import Outcome, Source

pytestmark = pytest.mark.needs_sqlalchemy
sa = pytest.importorskip("sqlalchemy")
orm = pytest.importorskip("sqlalchemy.orm")


@pytest.fixture(autouse=True)
def _keep_mapped_classes() -> Iterator[None]:
    """A registry holds its mapped classes weakly: the tests' throwaway classes must outlive a cyclic collection."""
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def _column(name: str, type_: str = "INTEGER", *, nullable: bool = True, autoincrement: bool = False) -> dict[str, Any]:
    return {"name": name, "type": type_, "nullable": nullable, "autoincrement": autoincrement}


def _table(name: str, *columns: dict[str, Any], pk: tuple[str, ...] = ("id",), fks: tuple[dict[str, Any], ...] = (),
           indexes: tuple[dict[str, Any], ...] = (), schema: str | None = None) -> dict[str, Any]:  # fmt: skip
    return {"schema": schema, "name": name, "truncated": False, "columns": list(columns), "primaryKey": list(pk),
            "foreignKeys": list(fks), "indexes": list(indexes)}  # fmt: skip


def _source(models: tuple[object, ...], *tables: dict[str, Any], dialect: str = "postgresql",
            vendor: dict[str, Any] | None = None) -> Source:  # fmt: skip
    catalog: dict[str, Any] = {
        "dialect": dialect, "tables": list(tables), "tableCount": len(tables), "truncated": False,
        "complete": True, "diagnostics": [], "server": {}, "orm": rules_orm.facts(models),
    }  # fmt: skip
    if vendor is not None:
        catalog["vendor"] = vendor
    return Source("db", dialect, "driver", "AVAILABLE", None, catalog)


def _check(rule_id: str, source: Source) -> Outcome:
    rule = next((r for r in rules_orm.RULES if r.definition.id == rule_id), None)
    assert rule is not None, f"rule {rule_id} not registered"
    return rule.check(source)


def _targets(outcome: Outcome) -> list[str] | str:
    return [target for target, _message, _identity in outcome] if isinstance(outcome, list) else outcome


def _users(**columns: Any) -> Any:
    """A configured registry mapping ``users`` with an integer ``id`` key and the given extra columns."""
    reg = orm.registry()
    table = sa.Table("users", reg.metadata, sa.Column("id", sa.Integer, primary_key=True), *columns.values())
    reg.map_imperatively(type("User", (), {}), table)
    reg.configure()
    return reg


ID = _column("id", nullable=False, autoincrement=True)


def test_scan_never_configures_mappers() -> None:
    # spec §5.8: the ORM rules read mappers only through the configured-gate, never configure_mappers()
    reg = orm.registry()
    parent = sa.Table("parent", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    parent_class = type("Parent", (), {})
    mapper = reg.map_imperatively(parent_class, parent, properties={"children": orm.relationship("NotYetDeclared")})
    source = _source((reg,), _table("parent", ID))

    outcomes = [rule.check(source) for rule in rules_orm.RULES]
    report.evaluate([source])

    assert mapper.configured is False
    assert all(isinstance(outcome, str) for outcome in outcomes)


def test_unconfigured_registry_skips_orm_rules() -> None:
    reg = orm.registry()
    thing = sa.Table("thing", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    reg.map_imperatively(type("Thing", (), {}), thing)
    source = _source((reg,), _table("thing", ID))

    outcomes = {rule.definition.id: rule.check(source) for rule in rules_orm.RULES}

    assert set(outcomes) == {"DB-HIB-002", "DB-HIB-003", "DB-HIB-004", "DB-HIB-005", "DB-HIB-006", "DB-HIB-007",
                             "DB-HIB-009", "DB-HIB-010", "DB-HIB-011", "DB-HIB-012", "DB-HIB-013", "DB-HIB-014",
                             "DB-SQLA-001"}  # fmt: skip
    assert all(isinstance(o, str) and "not configured" in o for o in outcomes.values())


def test_orm_rules_skip_without_orm_facts() -> None:
    source = Source("db", "postgresql", "driver", "AVAILABLE", None, {"tables": [_table("users", ID)]})

    assert isinstance(_check("DB-HIB-002", source), str)


def test_hib_002_declared_table_missing() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests (an explicit table name absent from complete relation metadata)
    source = _source((_users(),), _table("accounts", ID))

    assert _targets(_check("DB-HIB-002", source)) == ["db/users"]


def test_hib_002_no_claim_from_a_cut_table_inventory() -> None:
    source = _source((_users(),), _table("accounts", ID))
    source.catalog["truncated"] = True

    assert isinstance(_check("DB-HIB-002", source), str)


def test_hib_003_declared_not_null_but_column_nullable() -> None:
    reg = _users(email=sa.Column("email", sa.String(50), nullable=False))
    source = _source((reg,), _table("users", ID, _column("email", "VARCHAR(50)", nullable=True)))

    assert _targets(_check("DB-HIB-003", source)) == ["db/users.email"]


def test_hib_003_matching_nullability_passes() -> None:
    reg = _users(email=sa.Column("email", sa.String(50), nullable=False))
    source = _source((reg,), _table("users", ID, _column("email", "VARCHAR(50)", nullable=False)))

    assert _check("DB-HIB-003", source) == []


def test_hib_004_declared_length_exceeds_column() -> None:
    reg = _users(name=sa.Column("name", sa.String(100)))
    source = _source((reg,), _table("users", ID, _column("name", "VARCHAR(40)")))

    assert _targets(_check("DB-HIB-004", source)) == ["db/users.name"]


def test_hib_004_unbounded_physical_text_is_not_compared() -> None:
    reg = _users(name=sa.Column("name", sa.String(100)))
    source = _source((reg,), _table("users", ID, _column("name", "TEXT")))

    assert _check("DB-HIB-004", source) == []


def test_hib_005_declared_unique_without_enforcing_key() -> None:
    reg = _users(email=sa.Column("email", sa.String(50), unique=True))
    source = _source((reg,), _table("users", ID, _column("email", "VARCHAR(50)")))

    assert _targets(_check("DB-HIB-005", source)) == ["db/users(email)"]


def test_hib_005_unique_index_on_a_subset_enforces() -> None:
    reg = orm.registry()
    table = sa.Table("users", reg.metadata, sa.Column("id", sa.Integer, primary_key=True), sa.Column("a", sa.Integer),
                     sa.Column("b", sa.Integer), sa.UniqueConstraint("a", "b"))  # fmt: skip
    reg.map_imperatively(type("User", (), {}), table)
    reg.configure()
    index = {"name": "ux_a", "columns": ["a"], "unique": True, "options": {}}
    source = _source((reg,), _table("users", ID, _column("a"), _column("b"), indexes=(index,)))

    assert _check("DB-HIB-005", source) == []


def test_hib_005_skips_on_sqlite() -> None:
    # the SQLite inspector hides the indexes behind UNIQUE constraints, so absence cannot be claimed there
    reg = _users(email=sa.Column("email", sa.String(50), unique=True))
    source = _source((reg,), _table("users", ID, _column("email", "VARCHAR(50)")), dialect="sqlite")

    assert isinstance(_check("DB-HIB-005", source), str)


def test_hib_006_declared_column_missing() -> None:
    reg = _users(email=sa.Column("email", sa.String(50)))
    source = _source((reg,), _table("users", ID))

    assert _targets(_check("DB-HIB-006", source)) == ["db/users.email"]


def test_hib_007_declared_foreign_key_missing() -> None:
    reg = orm.registry()
    sa.Table("orgs", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    users = sa.Table("users", reg.metadata, sa.Column("id", sa.Integer, primary_key=True),
                     sa.Column("org_id", sa.ForeignKey("orgs.id")))  # fmt: skip
    reg.map_imperatively(type("User", (), {}), users)
    reg.configure()
    source = _source((reg,), _table("users", ID, _column("org_id")), _table("orgs", ID))

    assert _targets(_check("DB-HIB-007", source)) == ["db/users(org_id)"]


def test_hib_007_matching_foreign_key_passes() -> None:
    reg = orm.registry()
    sa.Table("orgs", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    users = sa.Table("users", reg.metadata, sa.Column("id", sa.Integer, primary_key=True),
                     sa.Column("org_id", sa.ForeignKey("orgs.id")))  # fmt: skip
    reg.map_imperatively(type("User", (), {}), users)
    reg.configure()
    fk = {"name": "fk", "columns": ["org_id"], "referredSchema": None, "referredTable": "orgs",
          "referredColumns": ["id"], "options": {}}  # fmt: skip
    detail = {"schema": None, "table": "users", "constraint": "fk", "enforced": True, "validated": True}
    source = _source(
        (reg,),
        _table("users", ID, _column("org_id"), fks=(fk,)),
        _table("orgs", ID),
        vendor={"fkDetails": {"rows": [detail], "truncated": False}},
    )

    assert _check("DB-HIB-007", source) == []


def test_hib_007_postgres_requires_observed_enforcement_rather_than_absence_from_not_valid() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.postgresAssociationRequiresObservedEnforcementRatherThanAbsenceFromNotValidResults  # noqa: E501
    rule = next(r for r in rules_orm.RULES if r.definition.id == "DB-HIB-007")
    assert (
        "Observed definitions with unknown enforcement remain unknown; historical row validation is not inferred."
        in (rule.definition.description)
    )

    reg = orm.registry()
    sa.Table("orgs", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    users = sa.Table("users", reg.metadata, sa.Column("id", sa.Integer, primary_key=True),
                     sa.Column("org_id", sa.ForeignKey("orgs.id")))  # fmt: skip
    reg.map_imperatively(type("User", (), {}), users)
    reg.configure()
    fk = {"name": "fk_customer", "columns": ["org_id"], "referredSchema": None, "referredTable": "orgs",
          "referredColumns": ["id"], "options": {}}  # fmt: skip

    for enforced in (None, False, True):
        vendor = {
            "notValid": {"rows": [], "truncated": False},
            "fkDetails": {
                "rows": [
                    {
                        "schema": None,
                        "table": "users",
                        "constraint": "fk_customer",
                        "enforced": enforced,
                        "validated": True,
                    }
                ],
                "truncated": False,
            },
        }
        source = _source((reg,), _table("users", ID, _column("org_id"), fks=(fk,)), _table("orgs", ID), vendor=vendor)
        outcome = _check("DB-HIB-007", source)
        if enforced is True:
            assert outcome == []
        elif enforced is False:
            assert outcome == "A matching physical foreign-key definition is reported disabled/not enforced."
        else:
            assert outcome == "A matching physical foreign-key definition is observed, but enforcement is unknown."

    # NOT VALID alone (validated=False) does not make a known-enforced FK fail or pass by itself
    not_valid_enforced = {
        "notValid": {"rows": [{"tbl": "users", "name": "fk_customer", "type": "f"}], "truncated": False},
        "fkDetails": {
            "rows": [
                {"schema": None, "table": "users", "constraint": "fk_customer", "enforced": True, "validated": False}
            ],
            "truncated": False,
        },
    }
    source_not_valid = _source(
        (reg,), _table("users", ID, _column("org_id"), fks=(fk,)), _table("orgs", ID), vendor=not_valid_enforced
    )
    assert _check("DB-HIB-007", source_not_valid) == []


def test_hib_007_postgres_missing_unread_or_ambiguous_fk_detail_skips() -> None:
    reg = orm.registry()
    sa.Table("orgs", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    users = sa.Table("users", reg.metadata, sa.Column("id", sa.Integer, primary_key=True),
                     sa.Column("org_id", sa.ForeignKey("orgs.id")))  # fmt: skip
    reg.map_imperatively(type("User", (), {}), users)
    reg.configure()
    fk = {"name": "fk_customer", "columns": ["org_id"], "referredSchema": None, "referredTable": "orgs",
          "referredColumns": ["id"], "options": {}}  # fmt: skip
    row = {"schema": None, "table": "users", "constraint": "fk_customer", "enforced": True, "validated": True}
    vendors: tuple[dict[str, Any] | None, ...] = (
        None,
        {},
        {"fkDetails": {"error": "permission denied"}},
        {"fkDetails": {"rows": [], "truncated": False}},
        {"fkDetails": {"rows": [row, row], "truncated": False}},
    )
    for vendor in vendors:
        source = _source((reg,), _table("users", ID, _column("org_id"), fks=(fk,)), _table("orgs", ID), vendor=vendor)
        outcome = _check("DB-HIB-007", source)
        assert outcome == "A matching physical foreign-key definition is observed, but enforcement is unknown."


def test_hib_007_mysql_mariadb_sqlite_stay_known_enforced() -> None:
    reg = orm.registry()
    sa.Table("orgs", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    users = sa.Table("users", reg.metadata, sa.Column("id", sa.Integer, primary_key=True),
                     sa.Column("org_id", sa.ForeignKey("orgs.id")))  # fmt: skip
    reg.map_imperatively(type("User", (), {}), users)
    reg.configure()
    fk = {"name": "fk_customer", "columns": ["org_id"], "referredSchema": None, "referredTable": "orgs",
          "referredColumns": ["id"], "options": {}}  # fmt: skip
    for dialect in ("mysql", "mariadb", "sqlite"):
        source = _source((reg,), _table("users", ID, _column("org_id"), fks=(fk,)), _table("orgs", ID), dialect=dialect)
        assert _check("DB-HIB-007", source) == []


def test_hib_009_identity_key_without_database_generation() -> None:
    reg = orm.registry()
    table = sa.Table("users", reg.metadata, sa.Column("id", sa.Integer, sa.Identity(), primary_key=True))
    reg.map_imperatively(type("User", (), {}), table)
    reg.configure()
    source = _source((reg,), _table("users", _column("id", nullable=False, autoincrement=False)))

    assert _targets(_check("DB-HIB-009", source)) == ["db/users.id"]


def test_hib_009_skips_on_sqlite() -> None:
    reg = orm.registry()
    table = sa.Table("users", reg.metadata, sa.Column("id", sa.Integer, sa.Identity(), primary_key=True))
    reg.map_imperatively(type("User", (), {}), table)
    reg.configure()
    source = _source((reg,), _table("users", _column("id", autoincrement=False)), dialect="sqlite")

    assert isinstance(_check("DB-HIB-009", source), str)


def test_hib_010_declared_scale_exceeds_column() -> None:
    reg = _users(price=sa.Column("price", sa.Numeric(10, 4)))
    source = _source((reg,), _table("users", ID, _column("price", "NUMERIC(10, 2)")))

    assert _targets(_check("DB-HIB-010", source)) == ["db/users.price"]


def test_hib_010_declared_integer_digits_exceed_column() -> None:
    reg = _users(price=sa.Column("price", sa.Numeric(12, 2)))
    source = _source((reg,), _table("users", ID, _column("price", "DECIMAL(8,2)")))

    assert _targets(_check("DB-HIB-010", source)) == ["db/users.price"]


def test_hib_010_unconstrained_numeric_is_not_compared() -> None:
    reg = _users(price=sa.Column("price", sa.Numeric(12, 2)))
    source = _source((reg,), _table("users", ID, _column("price", "NUMERIC")))

    assert _check("DB-HIB-010", source) == []


def _orders_with_index(*indexes: Any, customer_index: bool = False) -> Any:
    reg = orm.registry()
    table = sa.Table(
        "orders",
        reg.metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("customer_id", sa.Integer, index=customer_index),
        sa.Column("created_at", sa.String(32)),
        *indexes,
    )
    reg.map_imperatively(type("Order", (), {}), table)
    reg.configure()
    return reg


def test_hib_011_missing_declared_index_and_direction_matching() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.declaredJpaIndexReportsViolationWhenMissingAndPassesWhenLeadingIndexAndDirectionMatch  # noqa: E501
    reg = _orders_with_index(sa.Index("ix_orders_customer_created", "customer_id", sa.desc("created_at")))
    cols = (ID, _column("customer_id"), _column("created_at", "TIMESTAMP"))

    missing = _check("DB-HIB-011", _source((reg,), _table("orders", *cols)))
    assert isinstance(missing, list)
    assert len(missing) == 1
    assert missing[0][0] == "db/orders(customer_id, created_at)"
    assert "ix_orders_customer_created" in missing[0][1]
    assert "orders(customer_id, created_at)" in missing[0][1]

    matching = {
        "name": "idx_physical",
        "columns": ["customer_id", "created_at"],
        "unique": False,
        "column_sorting": {"created_at": "('desc',)"},
        "options": {},
    }
    assert _check("DB-HIB-011", _source((reg,), _table("orders", *cols, indexes=(matching,)))) == []

    wrong_dir = {
        "name": "idx_wrong_dir",
        "columns": ["customer_id", "created_at"],
        "unique": False,
        "column_sorting": {"created_at": "('asc',)"},
        "options": {},
    }
    assert _targets(_check("DB-HIB-011", _source((reg,), _table("orders", *cols, indexes=(wrong_dir,))))) == [
        "db/orders(customer_id, created_at)"
    ]

    partial = {
        "name": "ix_partial",
        "columns": ["customer_id", "created_at"],
        "unique": False,
        "column_sorting": {"created_at": "('desc',)"},
        "options": {"postgresql_where": "customer_id > 0"},
    }
    assert _targets(_check("DB-HIB-011", _source((reg,), _table("orders", *cols, indexes=(partial,))))) == [
        "db/orders(customer_id, created_at)"
    ]


def test_hib_011_column_index_true_and_standalone_unique_index() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.declaredJpaIndexReportsViolationWhenMissingAndPassesWhenLeadingIndexAndDirectionMatch  # noqa: E501
    cols = (ID, _column("customer_id"), _column("created_at", "TIMESTAMP"))

    reg_col_index = _orders_with_index(customer_index=True)
    assert _targets(_check("DB-HIB-011", _source((reg_col_index,), _table("orders", *cols)))) == [
        "db/orders(customer_id)"
    ]

    reg_unique = _orders_with_index(sa.Index("uk_orders_customer", "customer_id", unique=True))
    non_unique = {"name": "idx_non_unique", "columns": ["customer_id"], "unique": False, "options": {}}
    assert _targets(_check("DB-HIB-011", _source((reg_unique,), _table("orders", *cols, indexes=(non_unique,))))) == [
        "db/orders(customer_id)"
    ]
    unique_ix = {"name": "idx_unique", "columns": ["customer_id"], "unique": True, "options": {}}
    assert _check("DB-HIB-011", _source((reg_unique,), _table("orders", *cols, indexes=(unique_ix,)))) == []


def test_hib_011_skips_when_no_declared_index_or_inventory_truncated() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.declaredJpaIndexReportsViolationWhenMissingAndPassesWhenLeadingIndexAndDirectionMatch  # noqa: E501
    cols = (ID, _column("customer_id"), _column("created_at", "TIMESTAMP"))
    assert isinstance(_check("DB-HIB-011", _source((_users(),), _table("users", ID))), str)

    reg = _orders_with_index(customer_index=True)
    truncated_table = _table("orders", *cols)
    truncated_table["truncated"] = True
    assert isinstance(_check("DB-HIB-011", _source((reg,), truncated_table)), str)


def test_hib_011_broken_or_invalid_index_is_not_double_reported() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.declaredJpaIndexReportsViolationWhenMissingAndPassesWhenLeadingIndexAndDirectionMatch  # noqa: E501
    reg = _orders_with_index(customer_index=True)
    cols = (ID, _column("customer_id"), _column("created_at", "TIMESTAMP"))
    invalid_ix = {
        "name": "ix_orders_customer_id",
        "columns": ["customer_id"],
        "unique": False,
        "options": {"postgresql_invalid": "True"},
    }
    vendor = {"invalidIndexes": {"rows": [{"tbl": "orders", "idx": "ix_orders_customer_id"}], "truncated": False}}
    assert _check("DB-HIB-011", _source((reg,), _table("orders", *cols, indexes=(invalid_ix,)), vendor=vendor)) == []


def _order_customer_registry(*, fk_nullable: bool = False, innerjoin: bool = False) -> Any:
    reg = orm.registry()
    customers = sa.Table("customers", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    orders = sa.Table(
        "orders",
        reg.metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("customer_id", sa.Integer, sa.ForeignKey("customers.id"), nullable=fk_nullable),
    )
    customer_cls = type("Customer", (), {})
    order_cls = type("Order", (), {})
    reg.map_imperatively(customer_cls, customers)
    reg.map_imperatively(
        order_cls, orders, properties={"customer": orm.relationship(customer_cls, innerjoin=innerjoin)}
    )
    reg.configure()
    return reg


def test_hib_012_non_nullable_join_column_allows_null_and_passes_when_not_null() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.nonNullableJoinColumnBackedByNullablePhysicalColumnIsReported
    reg = _order_customer_registry(fk_nullable=False)
    nullable_source = _source(
        (reg,), _table("orders", ID, _column("customer_id", nullable=True)), _table("customers", ID)
    )

    violation = _check("DB-HIB-012", nullable_source)
    assert isinstance(violation, list)
    assert len(violation) == 1
    assert violation[0][0] == "db/orders.customer_id"
    assert "Order.customer" in violation[0][1]
    assert "orders.customer_id" in violation[0][1]
    assert "allows NULL" in violation[0][1]
    # BootUI routes owning to-one join columns to DB-HIB-012 instead of DB-HIB-003, avoiding duplicate reports.
    assert _check("DB-HIB-003", nullable_source) == []

    not_null_source = _source(
        (reg,), _table("orders", ID, _column("customer_id", nullable=False)), _table("customers", ID)
    )
    assert _check("DB-HIB-012", not_null_source) == []


def test_hib_012_innerjoin_true_on_nullable_fk_column_reports_mismatch() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.nonNullableJoinColumnBackedByNullablePhysicalColumnIsReported
    reg = _order_customer_registry(fk_nullable=True, innerjoin=True)
    nullable_source = _source(
        (reg,), _table("orders", ID, _column("customer_id", nullable=True)), _table("customers", ID)
    )
    assert _targets(_check("DB-HIB-012", nullable_source)) == ["db/orders.customer_id"]

    not_null_source = _source(
        (reg,), _table("orders", ID, _column("customer_id", nullable=False)), _table("customers", ID)
    )
    assert _check("DB-HIB-012", not_null_source) == []


def test_hib_012_skips_nullable_associations_scalar_fks_and_inheritance() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.nonNullableJoinColumnBackedByNullablePhysicalColumnIsReported
    nullable_rel = _order_customer_registry(fk_nullable=True, innerjoin=False)
    assert isinstance(
        _check(
            "DB-HIB-012",
            _source((nullable_rel,), _table("orders", ID, _column("customer_id")), _table("customers", ID)),
        ),
        str,
    )

    # A non-nullable FK column without an owning to-one relationship remains owned by DB-HIB-003.
    reg_no_rel = orm.registry()
    sa.Table("customers", reg_no_rel.metadata, sa.Column("id", sa.Integer, primary_key=True))
    orders_no_rel = sa.Table(
        "orders",
        reg_no_rel.metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("customer_id", sa.Integer, sa.ForeignKey("customers.id"), nullable=False),
    )
    reg_no_rel.map_imperatively(type("Order", (), {}), orders_no_rel)
    reg_no_rel.configure()
    no_rel_source = _source((reg_no_rel,), _table("orders", ID, _column("customer_id", nullable=True)))
    assert isinstance(_check("DB-HIB-012", no_rel_source), str)
    assert _targets(_check("DB-HIB-003", no_rel_source)) == ["db/orders.customer_id"]

    # Inheritance hierarchies are excluded, matching BootUI.
    reg_inh = orm.registry()
    customers = sa.Table("customers", reg_inh.metadata, sa.Column("id", sa.Integer, primary_key=True))
    orders = sa.Table(
        "orders",
        reg_inh.metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("kind", sa.String(20)),
        sa.Column("customer_id", sa.Integer, sa.ForeignKey("customers.id"), nullable=False),
    )
    customer_cls = type("Customer", (), {})
    base_cls = type("BaseOrder", (), {})
    sub_cls = type("SubOrder", (base_cls,), {})
    reg_inh.map_imperatively(customer_cls, customers)
    reg_inh.map_imperatively(
        base_cls,
        orders,
        polymorphic_on=orders.c.kind,
        polymorphic_identity="base",
        properties={"customer": orm.relationship(customer_cls)},
    )
    reg_inh.map_imperatively(sub_cls, inherits=base_cls, polymorphic_identity="sub")
    reg_inh.configure()
    inh_source = _source(
        (reg_inh,), _table("orders", ID, _column("customer_id", nullable=True)), _table("customers", ID)
    )
    assert isinstance(_check("DB-HIB-012", inh_source), str)


def test_hib_013_enum_constant_exceeds_bounded_column_and_passes_when_wide_enough() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.enumConstantLongerThanPhysicalCharacterColumnIsHighSeverityViolation
    class OrderStatus(enum.Enum):
        OPEN = "o"
        AWAITING_MANUAL_APPROVAL = "a"

    reg = _users(status=sa.Column("status", sa.Enum(OrderStatus)))
    narrow = _source((reg,), _table("users", ID, _column("status", "VARCHAR(16)")))
    violation = _check("DB-HIB-013", narrow)
    assert isinstance(violation, list)
    assert len(violation) == 1
    assert violation[0][0] == "db/users.status"
    assert "AWAITING_MANUAL_APPROVAL" in violation[0][1]
    assert "length 24" in violation[0][1]
    assert "VARCHAR(16)" in violation[0][1]
    assert "AWAITING_MANUAL_APPROVAL" not in violation[0][2]

    rule = next(r for r in rules_orm.RULES if r.definition.id == "DB-HIB-013")
    assert rule.definition.severity == "HIGH"

    wide = _source((reg,), _table("users", ID, _column("status", "VARCHAR(24)")))
    assert _check("DB-HIB-013", wide) == []

    for excluded_type in ("TEXT", "VARCHAR", "VARCHAR(2147483647)", "ENUM('OPEN', 'AWAITING_MANUAL_APPROVAL')"):
        excluded = _source((reg,), _table("users", ID, _column("status", excluded_type)))
        assert isinstance(_check("DB-HIB-013", excluded), str)


def test_hib_013_honours_values_callable_without_calling_host_code() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.enumConstantLongerThanPhysicalCharacterColumnIsHighSeverityViolation
    class CodedStatus(enum.Enum):
        OPEN = "open"
        ARCHIVED = "archived_with_long_audit_tag"

    calls = 0

    def values_callable(cls: type[CodedStatus]) -> list[str]:
        nonlocal calls
        calls += 1
        return [member.value for member in cls]

    reg = _users(status=sa.Column("status", sa.Enum(CodedStatus, values_callable=values_callable)))
    assert calls == 1

    narrow = _source((reg,), _table("users", ID, _column("status", "VARCHAR(16)")))
    violation = _check("DB-HIB-013", narrow)
    assert calls == 1
    assert isinstance(violation, list)
    assert len(violation) == 1
    assert "archived_with_long_audit_tag" in violation[0][1]
    assert "length 28" in violation[0][1]

    class DecoratedEnum(sa.TypeDecorator[Any]):
        impl = sa.Enum(CodedStatus)
        cache_ok = True

    reg_dec = _users(status=sa.Column("status", DecoratedEnum()))
    assert isinstance(
        _check("DB-HIB-013", _source((reg_dec,), _table("users", ID, _column("status", "VARCHAR(4)")))), str
    )


def test_hib_013_skips_without_enum_columns_or_when_values_unreadable() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.enumConstantLongerThanPhysicalCharacterColumnIsHighSeverityViolation
    assert isinstance(_check("DB-HIB-013", _source((_users(),), _table("users", ID))), str)

    class EmptyEnum(enum.Enum):
        pass

    reg = _users(status=sa.Column("status", sa.Enum(EmptyEnum)))
    source = _source((reg,), _table("users", ID, _column("status", "VARCHAR(8)")))
    assert isinstance(_check("DB-HIB-013", source), str)


def _orders_with_sequence(seq: Any, *, as_server_default: bool = False) -> Any:
    reg = orm.registry()
    if as_server_default:
        id_col = sa.Column("id", sa.Integer, server_default=seq.next_value(), primary_key=True)
    else:
        id_col = sa.Column("id", sa.Integer, seq, primary_key=True)
    table = sa.Table("orders", reg.metadata, id_col)
    reg.map_imperatively(type("Order", (), {}), table)
    reg.configure()
    return reg


def test_hib_014_missing_sequence_in_postgres_inventory_and_passes_when_present() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.missingDeclaredSequenceGeneratorInPostgresAndOracleInventoriesIsReported  # noqa: E501
    reg = _orders_with_sequence(sa.Sequence("orders_id_seq"))
    empty_vendor = {"sequences": {"rows": [], "truncated": False}}
    missing = _check("DB-HIB-014", _source((reg,), _table("orders", ID), vendor=empty_vendor))
    assert isinstance(missing, list)
    assert len(missing) == 1
    assert missing[0][0] == "db/orders.id"
    assert "orders_id_seq" in missing[0][1]
    assert "sequence=orders_id_seq" in missing[0][2]

    rule = next(r for r in rules_orm.RULES if r.definition.id == "DB-HIB-014")
    assert rule.definition.severity == "HIGH"

    present_vendor = {"sequences": {"rows": [{"seq": "orders_id_seq", "schema": "public"}], "truncated": False}}
    assert _check("DB-HIB-014", _source((reg,), _table("orders", ID), vendor=present_vendor)) == []

    # A schema given as SQLAlchemy takes it resolves against the observed inventory.
    reg_schema = _orders_with_sequence(sa.Sequence("orders_id_seq", schema="public"))
    assert _check("DB-HIB-014", _source((reg_schema,), _table("orders", ID), vendor=present_vendor)) == []

    # Sequence.next_value() in server_default is also recognized.
    reg_sd = _orders_with_sequence(sa.Sequence("orders_id_seq"), as_server_default=True)
    assert _targets(_check("DB-HIB-014", _source((reg_sd,), _table("orders", ID), vendor=empty_vendor))) == [
        "db/orders.id"
    ]
    assert _check("DB-HIB-014", _source((reg_sd,), _table("orders", ID), vendor=present_vendor)) == []


def test_hib_014_skips_unsupported_dialect_truncated_denied_cross_schema_and_callable_default() -> None:
    # ported: DatabaseAdvisorHibernateRulesTests.missingDeclaredSequenceGeneratorInPostgresAndOracleInventoriesIsReported  # noqa: E501
    reg = _orders_with_sequence(sa.Sequence("orders_id_seq"))
    empty_vendor = {"sequences": {"rows": [], "truncated": False}}

    for dialect in ("mysql", "mariadb", "sqlite"):
        assert isinstance(_check("DB-HIB-014", _source((reg,), _table("orders", ID), dialect=dialect)), str)

    assert isinstance(_check("DB-HIB-014", _source((reg,), _table("orders", ID), vendor=None)), str)
    assert isinstance(_check("DB-HIB-014", _source((reg,), _table("orders", ID), vendor={})), str)
    assert isinstance(
        _check(
            "DB-HIB-014",
            _source((reg,), _table("orders", ID), vendor={"sequences": {"rows": [], "truncated": True}}),
        ),
        str,
    )
    assert isinstance(
        _check(
            "DB-HIB-014",
            _source((reg,), _table("orders", ID), vendor={"sequences": {"error": "permission denied"}}),
        ),
        str,
    )

    # Sequence targeting a schema outside the current_schema()-scoped inventory skips instead of false HIGH.
    reg_other_schema = _orders_with_sequence(sa.Sequence("orders_id_seq", schema="sales"))
    present_public = {"sequences": {"rows": [{"seq": "orders_id_seq", "schema": "public"}], "truncated": False}}
    assert isinstance(
        _check("DB-HIB-014", _source((reg_other_schema,), _table("orders", ID), vendor=present_public)), str
    )

    # Optional sequences are ignored on PostgreSQL, and callable defaults are never invoked.
    reg_optional = _orders_with_sequence(sa.Sequence("orders_id_seq", optional=True))
    assert isinstance(_check("DB-HIB-014", _source((reg_optional,), _table("orders", ID), vendor=empty_vendor)), str)

    called = False

    def host_default() -> int:
        nonlocal called
        called = True
        return 1

    reg_callable = _users(code=sa.Column("code", sa.Integer, default=host_default))
    assert isinstance(_check("DB-HIB-014", _source((reg_callable,), _table("users", ID), vendor=empty_vendor)), str)
    assert called is False


def _sequence_outcome(sequence: Any, observed: str, schema: str = "public") -> Outcome:
    vendor = {"sequences": {"rows": [{"seq": observed, "schema": schema}], "truncated": False}}
    reg = _orders_with_sequence(sequence)
    return _check("DB-HIB-014", _source((reg,), _table("orders", ID), vendor=vendor))


def test_hib_014_matches_a_capitalised_name_exactly_as_sqlalchemy_quotes_it() -> None:
    assert _targets(_sequence_outcome(sa.Sequence("OrdersSeq"), "ordersseq")) == ["db/orders.id"]
    assert _sequence_outcome(sa.Sequence("OrdersSeq"), "OrdersSeq") == []


def test_hib_014_folds_a_name_declared_unquoted() -> None:
    assert _sequence_outcome(sa.Sequence("OrdersSeq", quote=False), "ordersseq") == []


def test_hib_014_does_not_match_a_capitalised_schema_against_the_folded_one() -> None:
    sequence = sa.Sequence("orders_id_seq", schema="Public")
    assert isinstance(_sequence_outcome(sequence, "orders_id_seq"), str)


def test_hib_014_reads_a_dot_as_a_schema_separator_in_a_name_declared_unquoted() -> None:
    assert _sequence_outcome(sa.Sequence("Public.orders_id_seq", quote=False), "orders_id_seq") == []


def test_hib_014_reads_a_dot_in_a_sequence_name_as_part_of_the_name() -> None:
    hit = _sequence_outcome(sa.Sequence("public.orders_id_seq"), "orders_id_seq")
    assert _targets(hit) == ["db/orders.id"]


@pytest.mark.parametrize(
    "name", ["db.public.orders_id_seq", '"Sales".orders_id_seq', '"OrdersSeq"'], ids=["three-part", "schema", "name"]
)
def test_hib_014_does_not_check_sql_text_it_cannot_resolve(name: str) -> None:
    outcome = _sequence_outcome(sa.Sequence(name, quote=False), "other_seq")
    assert isinstance(outcome, str)
    assert "cannot be resolved" in outcome


def _outcome_beside_a_present_sequence(sequence: Any) -> Outcome:
    reg = orm.registry()
    columns = [
        sa.Column("id", sa.Integer, sa.Sequence("orders_id_seq"), primary_key=True),
        sa.Column("number", sa.Integer, sequence),
    ]
    table = sa.Table("orders", reg.metadata, *columns)
    reg.map_imperatively(type("Order", (), {}), table)
    reg.configure()
    vendor = {"sequences": {"rows": [{"seq": "orders_id_seq", "schema": "public"}], "truncated": False}}
    return _check("DB-HIB-014", _source((reg,), _table("orders", ID, _column("number")), vendor=vendor))


def test_hib_014_does_not_check_a_dotted_unquoted_name_beside_a_schema() -> None:
    outcome = _sequence_outcome(sa.Sequence("a.orders_id_seq", schema="public", quote=False), "other_seq")
    assert isinstance(outcome, str)
    assert "cannot be resolved" in outcome


def test_hib_014_does_not_pass_when_one_sequence_cannot_be_resolved() -> None:
    outcome = _outcome_beside_a_present_sequence(sa.Sequence("db.public.number_seq", quote=False))
    assert isinstance(outcome, str)
    assert "cannot be resolved" in outcome


def test_hib_014_does_not_pass_when_one_sequence_is_outside_the_inventory() -> None:
    outcome = _outcome_beside_a_present_sequence(sa.Sequence("number_seq", schema="sales"))
    assert isinstance(outcome, str)
    assert "targets schema `sales`" in outcome


def test_hib_014_reports_a_missing_sequence_when_the_named_current_schema_has_none() -> None:
    vendor = {
        "sequences": {"rows": [], "truncated": False},
        "currentSchema": {"rows": [{"schema": "public"}], "truncated": False},
    }
    reg = _orders_with_sequence(sa.Sequence("orders_id_seq", schema="public"))

    assert _targets(_check("DB-HIB-014", _source((reg,), _table("orders", ID), vendor=vendor))) == ["db/orders.id"]


def test_scan_leaves_a_configurable_registry_unconfigured() -> None:
    # a registry that configure_mappers() *could* configure: a scan that configured it would flip mapper.configured
    reg = orm.registry()
    sa.Table("child", reg.metadata, sa.Column("id", sa.Integer, primary_key=True),
             sa.Column("parent_id", sa.ForeignKey("parent.id")))  # fmt: skip
    parent = sa.Table("parent", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    child_class, parent_class = type("Child", (), {}), type("Parent", (), {})
    reg.map_imperatively(child_class, reg.metadata.tables["child"])
    mapper = reg.map_imperatively(parent_class, parent, properties={"children": orm.relationship(child_class)})
    source = _source((reg,), _table("parent", ID), _table("child", ID, _column("parent_id")))

    report.evaluate([source])
    outcomes = [rule.check(source) for rule in rules_orm.RULES]

    assert mapper.configured is False
    assert all(isinstance(outcome, str) for outcome in outcomes)


# DB-SQLA-001 regression coverage


def _joined_registry(*, lazy: Any = "joined", uselist: bool = True, secondary: bool = False) -> tuple[Any, Any]:
    reg = orm.registry()
    parent = sa.Table("parents", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    child = sa.Table(
        "children",
        reg.metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("parent_id", sa.ForeignKey("parents.id")),
    )
    cls = type("Parent", (), {})
    props = {"children": orm.relationship("Child", lazy=lazy, uselist=uselist)}
    if secondary:
        link = sa.Table(
            "parent_child",
            reg.metadata,
            sa.Column("parent_id", sa.ForeignKey("parents.id"), primary_key=True),
            sa.Column("child_id", sa.ForeignKey("children.id"), primary_key=True),
        )
        props["children"] = orm.relationship("Child", secondary=link, lazy=lazy)
    reg.map_imperatively(cls, parent, properties=props)
    reg.map_imperatively(type("Child", (), {}), child)
    reg.configure()
    return reg, cls


def test_joined_collection_relationship_is_flagged() -> None:
    reg, cls = _joined_registry()
    outcome = _check("DB-SQLA-001", _source((reg,), _table("parents", ID)))
    assert outcome == [
        (
            f"{cls.__module__}.{cls.__qualname__}.children",
            f'Relationship `{cls.__qualname__}.children` is a collection mapped with lazy="joined".',
            f"model={cls.__module__}.{cls.__qualname__}|relationship=children",
        )
    ]


def test_lazy_false_collection_is_flagged() -> None:
    reg, cls = _joined_registry(lazy=False)
    outcome = _check("DB-SQLA-001", _source((reg,), _table("parents", ID)))
    assert outcome == [
        (
            f"{cls.__module__}.{cls.__qualname__}.children",
            f"Relationship `{cls.__qualname__}.children` is a collection mapped with lazy=False.",
            f"model={cls.__module__}.{cls.__qualname__}|relationship=children",
        )
    ]


def test_joined_many_to_many_is_flagged() -> None:
    reg, cls = _joined_registry(secondary=True)
    outcome = _check("DB-SQLA-001", _source((reg,), _table("parents", ID)))
    assert outcome == [
        (
            f"{cls.__module__}.{cls.__qualname__}.children",
            f'Relationship `{cls.__qualname__}.children` is a collection mapped with lazy="joined".',
            f"model={cls.__module__}.{cls.__qualname__}|relationship=children",
        )
    ]


def test_joined_many_to_one_not_flagged() -> None:
    reg, _cls = _joined_registry(uselist=False)
    assert _check("DB-SQLA-001", _source((reg,), _table("parents", ID))) == []


def test_non_joined_collections_not_flagged() -> None:
    for lazy in ("selectin", "select", "subquery", "immediate", "dynamic", "write_only", "raise"):
        reg, _cls = _joined_registry(lazy=lazy)
        assert _check("DB-SQLA-001", _source((reg,), _table("parents", ID))) == []


def test_unconfigured_registry_skips_without_configuring() -> None:
    reg = orm.registry()
    table = sa.Table("parents", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    mapper = reg.map_imperatively(
        type("Parent", (), {}), table, properties={"children": orm.relationship("Missing", lazy="joined")}
    )
    outcome = _check("DB-SQLA-001", _source((reg,), _table("parents", ID)))
    assert outcome == rules_orm.UNCONFIGURED
    assert mapper.configured is False


def test_two_datasources_report_one_finding() -> None:
    reg, _cls = _joined_registry()
    first = _source((reg,), _table("parents", ID))
    second = Source("other", "postgresql", "driver", "AVAILABLE", None, first.catalog)
    result = report.evaluate([first, second])
    assert sum(f.rule_id == "DB-SQLA-001" for f in result.findings) == 1


def test_same_named_models_in_two_modules_have_distinct_identities() -> None:
    identities = []
    for module in ("package.first", "package.second"):
        reg, cls = _joined_registry()
        cls.__module__ = module
        outcome = _check("DB-SQLA-001", _source((reg,), _table("parents", ID)))
        identities.append(outcome[0][2] if isinstance(outcome, list) else "")
    assert identities[0] != identities[1]


def test_relationship_read_error_keeps_other_orm_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    reg, _cls = _joined_registry()
    other_reg, _other_cls = _joined_registry()
    original = rules_orm._relationship_items
    first = True

    def fail_one_mapper(mapper: Any) -> list[dict[str, Any]]:
        nonlocal first
        if first:
            first = False
            raise RuntimeError
        return original(mapper)

    monkeypatch.setattr(rules_orm, "_relationship_items", fail_one_mapper)
    source = _source((reg, other_reg), _table("parents", ID))

    assert source.catalog["orm"].get("errors")
    assert source.catalog["orm"].get("relationships")
    assert isinstance(_check("DB-HIB-002", source), list)


def test_relationship_read_error_skips_sqlalchemy_rule_when_no_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    reg, _cls = _joined_registry(lazy="selectin")
    monkeypatch.setattr(rules_orm, "_relationship_items", lambda _mapper: (_ for _ in ()).throw(RuntimeError()))
    source = _source((reg,), _table("parents", ID))
    outcome = _check("DB-SQLA-001", source)
    assert isinstance(outcome, str)


def test_relationship_read_error_keeps_sqlalchemy_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    reg, cls = _joined_registry()
    other = type("Other", (), {})
    table = sa.Table("other", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    reg.map_imperatively(other, table)
    reg.configure()
    original = rules_orm._relationship_items

    def fail_selectin(mapper: Any) -> list[dict[str, Any]]:
        if mapper.class_ is other:
            raise RuntimeError
        return original(mapper)

    monkeypatch.setattr(rules_orm, "_relationship_items", fail_selectin)
    source = _source((reg,), _table("parents", ID))
    outcome = _check("DB-SQLA-001", source)
    assert isinstance(outcome, list)
    assert len(outcome) == 1


def test_inherited_joined_relationship_reports_concrete_mapper_identities() -> None:
    reg = orm.registry()
    metadata = reg.metadata
    parent_table = sa.Table(
        "parents", metadata, sa.Column("id", sa.Integer, primary_key=True), sa.Column("kind", sa.String)
    )
    child_table = sa.Table(
        "children",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("parent_id", sa.Integer, sa.ForeignKey("parents.id")),
    )
    parent = type("Parent", (), {})
    child = type("Child", (parent,), {})
    other = type("Other", (), {})
    reg.map_imperatively(other, child_table)
    reg.map_imperatively(parent, parent_table, properties={"children": orm.relationship(other, lazy=False)})
    reg.map_imperatively(child, parent_table, inherits=parent, polymorphic_identity="child")
    reg.configure()
    outcome = _check("DB-SQLA-001", _source((reg,), _table("parents", ID), _table("children", ID)))
    assert isinstance(outcome, list)
    assert len(outcome) == 2
    assert outcome[0][2] != outcome[1][2]
    assert any("declared on" in item[1] for item in outcome)
    assert "declared on <test_rules_orm.Parent>" in " ".join(item[1] for item in outcome)
    assert all("lazy=False" in item[1] for item in outcome)


def test_fail_on_high_passes_with_this_finding() -> None:
    reg, _cls = _joined_registry()
    source = _source((reg,), _table("parents", ID))
    result = report.evaluate([source])
    finding = next((f for f in result.findings if f.rule_id == "DB-SQLA-001"), None)
    assert finding is not None
    run = AdvisorRun.of(
        "database-advisor",
        [finding],
        {"usable": True, "coverageComplete": True, "limitations": []},
        fail_on="HIGH",
    )
    assert run.status == "PASSED"


def test_scan_reads_mapper_metadata_without_side_effects(no_side_effects: Any) -> None:
    reg, _cls = _joined_registry()
    source = _source((reg,), _table("parents", ID))

    result = report.evaluate([source])

    assert any(f.rule_id == "DB-SQLA-001" for f in result.findings)


def test_source_scoped_rules_keep_repeated_identities(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only model-scoped rules collapse repeats; every other rule keeps each hit, as BootUI keeps multiplicity."""
    from sharpit.engine.collectors.database_advisor.catalog import Rule

    source_scoped = next(rule for rule in report.RULES if rule.definition.id != "DB-SQLA-001")
    definition = source_scoped.definition
    repeated = Rule(definition, lambda _s: [("t", "m", "same"), ("t", "m", "same")])
    monkeypatch.setattr(report, "RULES", (repeated,))
    first = _source((), _table("parents", ID))
    result = report.evaluate([first])
    assert sum(f.rule_id == definition.id for f in result.findings) == 2


def test_hib_011_keeps_the_skip_reason_beside_a_covered_index() -> None:
    reg = _orders_with_index(sa.Index("ix_created", "created_at"), customer_index=True)
    covering = {"name": "ix_customer", "columns": ["customer_id"], "unique": False, "options": {}}
    table = _table("orders", ID, _column("customer_id"), indexes=(covering,))

    outcome = _check("DB-HIB-011", _source((reg,), table))

    assert outcome == "Table `orders`: declared index column was not found in the observed columns."


def test_hib_012_keeps_the_skip_reason_beside_a_matching_join_column() -> None:
    reg = orm.registry()
    customers = sa.Table("customers", reg.metadata, sa.Column("id", sa.Integer, primary_key=True))
    orders = sa.Table(
        "orders",
        reg.metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("buyer_id", sa.Integer, sa.ForeignKey("customers.id"), nullable=False),
        sa.Column("seller_id", sa.Integer, sa.ForeignKey("customers.id"), nullable=False),
    )
    customer_cls, order_cls = type("Customer", (), {}), type("Order", (), {})
    reg.map_imperatively(customer_cls, customers)
    relations = {
        name: orm.relationship(customer_cls, foreign_keys=[orders.c[f"{name}_id"]]) for name in ("buyer", "seller")
    }
    reg.map_imperatively(order_cls, orders, properties=relations)
    reg.configure()
    observed = _table("orders", ID, _column("buyer_id", nullable=False))

    outcome = _check("DB-HIB-012", _source((reg,), observed, _table("customers", ID)))

    assert outcome == "Table `orders`: join column `seller_id` was not observed."


def test_hib_013_keeps_the_skip_reason_beside_a_wide_enough_enum_column() -> None:
    class State(enum.Enum):
        OPEN = "open"

    reg = _users(status=sa.Column("status", sa.Enum(State)), kind=sa.Column("kind", sa.Enum(State, name="kind")))

    outcome = _check("DB-HIB-013", _source((reg,), _table("users", ID, _column("status", "VARCHAR(16)"))))

    assert outcome == "Table `users`: enum column `kind` was not observed."
