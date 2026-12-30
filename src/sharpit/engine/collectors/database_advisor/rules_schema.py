"""Schema rules DB-SCHEMA-001..007 (port of BootUI's ``*Rule`` schema checks, 2.2.0) over the bounded catalog.

Each check reads one source's catalog (``sqla.inspect.catalog``: the connection's default schema) and returns its
findings, or why it could not look. A table whose index or column inventory was cut by a bound never yields a claim of
absence from that inventory.
"""

from __future__ import annotations

from typing import Any, cast

from sharpit.engine.advisors.rules import RuleDefinition
from sharpit.engine.collectors.database_advisor.catalog import (
    Hit,
    NoTargets,
    Outcome,
    PartialHits,
    Rule,
    Source,
    Table,
    identity,
    pairs,
    settled,
    unreadable,
    where,
)
from sharpit.engine.collectors.database_advisor.enforcement import fk_action_enabled
from sharpit.engine.collectors.database_advisor.index_compare_mysql import (
    duplicate_index_mysql,
    pk_overlap_mysql,
)

SCHEMA = "Schema"


MIGRATION_TABLES = frozenset(
    {
        "alembic_version",
        "flyway_schema_history",
        "schema_version",
        "databasechangelog",
        "databasechangeloglock",
        "changelog",
        "changeloglock",
    }
)
_NARROW = frozenset({"TINYINT", "SMALLINT", "INT2", "SMALLSERIAL", "SERIAL2"})
_MYSQL_FAMILY = ("mysql", "mariadb")


def _plain(index: dict[str, Any]) -> bool:
    """An ordinary B-tree index: no partial predicate, no other access method."""
    options = index["options"]
    return options.get("postgresql_where", "None") == "None" and options.get("postgresql_using", "btree") == "btree"


def _sorting(index: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    raw = cast("dict[object, object]", index.get("column_sorting") or {})
    return tuple((str(k), str(v)) for k, v in sorted(raw.items()) if str(v) != "('asc',)")


def _fk_label(fk: dict[str, Any], position: int) -> str:
    return fk["name"] or f"fk#{position + 1}"


def _missing_primary_key(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    return [
        (
            where(source, t),
            f"Datasource `{source.name}`: table `{t['name']}` has no primary key.",
            identity(source, t),
        )
        for t in source.tables
        if not t["primaryKey"] and t["name"].lower() not in MIGRATION_TABLES
    ]


def _foreign_key_access_path(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    hits: list[Hit] = []
    for t in source.tables:
        if t["truncated"]:  # an index past the bound could be the access path
            continue
        keys = [ix["columns"] for ix in t["indexes"] if _plain(ix)] + [t["primaryKey"]]
        for position, fk in enumerate(t["foreignKeys"]):
            columns = fk["columns"]
            if any(set(key[: len(columns)]) == set(columns) for key in keys):
                continue
            listed = ", ".join(columns)
            hits.append(
                (
                    where(source, t, f"({listed})"),
                    f"Datasource `{source.name}`: foreign key `{_fk_label(fk, position)}` on `{t['name']}"
                    f"({listed})` has no index leading on its columns.",
                    identity(source, t, f"fk={_fk_label(fk, position)}"),
                )
            )
    return hits


def _duplicate_index(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    if source.dialect in _MYSQL_FAMILY:
        return duplicate_index_mysql(source)
    hits: list[Hit] = []
    for t in source.tables:
        groups: dict[Any, list[str]] = {}
        for ix in t["indexes"]:
            if None not in ix["columns"]:  # an expression's definition is unknown, so it proves no equality
                key = (tuple(ix["columns"]), ix["unique"], _sorting(ix), tuple(sorted(ix["options"].items())))
                groups.setdefault(key, []).append(ix["name"])
        hits += pairs(source, t, groups, "indexes", "index")
    return hits


def _fk_mismatches(
    source: Source, t: dict[str, Any], fk: dict[str, Any], position: int, own: dict[str, Any], referred: dict[str, Any]
) -> tuple[list[Hit], bool]:
    """The mismatches, and whether every column pair was read: an unread side is unknown, never a mismatch."""
    hits: list[Hit] = []
    read = True
    for child, target in zip(fk["columns"], fk["referredColumns"], strict=False):
        if child not in own or target not in referred:
            read = False
            continue
        child_type = _comparable_type(own[child]["type"], source.dialect)
        target_type = _comparable_type(referred[target]["type"], source.dialect)
        if child_type != target_type:
            hits.append(
                (
                    where(source, t, f".{child}"),
                    f"Datasource `{source.name}`: `{t['name']}.{child}` is {child_type} but references "
                    f"`{fk['referredTable']}.{target}`, which is {target_type}.",
                    identity(source, t, f"fk={_fk_label(fk, position)}", f"column={child}"),
                )
            )
    return hits, read


def _comparable_type(type_name: str, dialect: str) -> str:
    normalized = type_name.strip().upper()
    if dialect != "postgresql":
        return normalized
    aliases = {
        "SMALLSERIAL": "SMALLINT",
        "SERIAL2": "SMALLINT",
        "INT2": "SMALLINT",
        "SERIAL": "INTEGER",
        "SERIAL4": "INTEGER",
        "INT4": "INTEGER",
        "BIGSERIAL": "BIGINT",
        "SERIAL8": "BIGINT",
        "INT8": "BIGINT",
    }
    if normalized in aliases:
        return aliases[normalized]
    if normalized in {"TEXT", "VARCHAR(2147483647)", "CHARACTER VARYING(2147483647)"}:
        return "UNBOUNDED TEXT"
    return normalized


def _foreign_key_type_mismatch(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    by_name = {t["name"]: t for t in source.tables}
    hits: list[Hit] = []
    complete = True
    for t in source.tables:
        own = {c["name"]: c for c in t["columns"]}
        for position, fk in enumerate(t["foreignKeys"]):
            parent = by_name.get(fk["referredTable"]) if fk["referredSchema"] is None else None
            referred = {c["name"]: c for c in parent["columns"]} if parent else {}
            found, read = _fk_mismatches(source, t, fk, position, own, referred)
            hits += found
            complete = complete and read
    return hits if complete else PartialHits(hits)


def _unique_index_duplicating_primary_key(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    if source.dialect in _MYSQL_FAMILY:
        return pk_overlap_mysql(source)
    # SQLAlchemy never lists the primary key's own index, so the constraint itself is the backing index
    return [
        (
            where(source, table, f".{index['name']}"),
            f"Datasource `{source.name}`: unique index `{index['name']}` on `{table['name']}` repeats the primary "
            "key's columns.",
            identity(source, table, f"index={index['name']}"),
        )
        for table in source.tables
        if not table["truncated"] and table["primaryKey"]
        for index in table["indexes"]
        if index["name"] != table.get("primaryKeyName")
        and index["unique"]
        and _plain(index)
        and not _sorting(index)
        and index["columns"] == table["primaryKey"]
    ]


def _duplicate_foreign_key(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    hits: list[Hit] = []
    for t in source.tables:
        groups: dict[Any, list[str]] = {}
        for position, fk in enumerate(t["foreignKeys"]):
            fk_pairs = frozenset(zip(fk["columns"], fk["referredColumns"], strict=False))
            key = (fk["referredSchema"], fk["referredTable"], fk_pairs, tuple(sorted(fk["options"].items())))
            groups.setdefault(key, []).append(_fk_label(fk, position))
        hits += pairs(source, t, groups, "foreign keys", "fk")
    return hits


def _narrow_generated_primary_key(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    hits: list[Hit] = []
    for t in source.tables:
        columns = {c["name"]: c for c in t["columns"]}
        key = columns.get(t["primaryKey"][0]) if len(t["primaryKey"]) == 1 else None
        if key and key["autoincrement"] and key["type"].split("(")[0].upper() in _NARROW:
            hits.append(
                (
                    where(source, t, f".{key['name']}"),
                    f"Datasource `{source.name}`: generated primary key `{t['name']}.{key['name']}` is "
                    f"{key['type']}, a narrow domain.",
                    identity(source, t, f"column={key['name']}"),
                )
            )
    return hits


def _fk_set_null_rules(fk: dict[str, Any]) -> tuple[bool, bool]:
    options = {str(k).lower(): str(v).upper() for k, v in fk.get("options", {}).items()}
    if options.get("enforced") in ("NO", "FALSE", "0"):
        return False, False
    delete_set_null = options.get("ondelete", "") in ("SET NULL", "SET_NULL")
    update_set_null = options.get("onupdate", "") in ("SET NULL", "SET_NULL")
    return delete_set_null, update_set_null


def _fk_action_and_trigger(delete_set_null: bool, update_set_null: bool) -> tuple[str, str]:
    if delete_set_null and update_set_null:
        return "ON DELETE SET NULL and ON UPDATE SET NULL", "delete or update"
    if delete_set_null:
        return "ON DELETE SET NULL", "delete"
    return "ON UPDATE SET NULL", "update"


def _fk_nullability(cols_by_name: dict[str, Any], fk_cols: list[str]) -> str:
    if any(cols_by_name.get(c, {}).get("nullable") is True for c in fk_cols):
        return "nullable"
    if all(cols_by_name.get(c, {}).get("nullable") is False for c in fk_cols):
        return "not_null"
    return "unknown"


def _fk_set_null_hit(
    source: Source, t: Table, fk: dict[str, Any], position: int, delete_set_null: bool, update_set_null: bool
) -> Hit:
    fk_cols = fk["columns"]
    action, trigger = _fk_action_and_trigger(delete_set_null, update_set_null)
    columns_text = (
        f"column {fk_cols[0]} is NOT NULL"
        if len(fk_cols) == 1
        else f"all referencing columns [{', '.join(fk_cols)}] are NOT NULL"
    )
    fk_name = _fk_label(fk, position)
    cols_repr = f"[{', '.join(fk_cols)}]"
    text = (
        f"{source.name}: {t['name']} foreign key {fk_name} {cols_repr} specifies {action}, but {columns_text}; "
        f"a parent {trigger} will fail the NOT NULL constraint."
    )
    return where(source, t, f": {fk_name}"), text, identity(source, t, f"fk={fk_name}")


def _pg_set_null_actions(
    source: Source, t: Table, fk: dict[str, Any], position: int, delete_set_null: bool, update_set_null: bool
) -> tuple[bool, bool, str | None]:
    unknown: str | None = None
    fk_name = _fk_label(fk, position)
    if delete_set_null:
        enabled = fk_action_enabled(source, t, fk, "delete")
        if enabled is None:
            unknown = f"{t['name']} foreign key {fk_name}: ON DELETE SET NULL trigger activation is unknown."
        delete_set_null = enabled is True
    if update_set_null:
        enabled = fk_action_enabled(source, t, fk, "update")
        if enabled is None:
            update_unknown = f"{t['name']} foreign key {fk_name}: ON UPDATE SET NULL trigger activation is unknown."
            unknown = f"{unknown} {update_unknown}" if unknown is not None else update_unknown
        update_set_null = enabled is True
    return delete_set_null, update_set_null, unknown


def _foreign_key_set_null_on_not_null_column(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    inactive: str | None = None
    for t in source.tables:
        table_eligible, table_unknown, table_inactive = _fk_set_null_table(source, t, hits)
        eligible += table_eligible
        unknown = unknown or table_unknown
        inactive = inactive or table_inactive
    return settled(hits, unknown) or (NoTargets(inactive) if eligible == 0 and inactive is not None else [])


def _fk_set_null_table(source: Source, t: Table, hits: list[Hit]) -> tuple[int, str | None, str | None]:
    """Returns ``(eligible, unknown_reason, inactive_pg_reason)`` while appending SET NULL hits to ``hits``."""
    eligible = 0
    unknown: str | None = None
    inactive: str | None = None
    cols_by_name = {c["name"]: c for c in t["columns"]}
    for position, fk in enumerate(t["foreignKeys"]):
        counted, fk_unknown, fk_inactive, hit = _fk_set_null_one(source, t, cols_by_name, fk, position)
        eligible += counted
        unknown = unknown or fk_unknown
        inactive = inactive or fk_inactive
        if hit is not None:
            hits.append(hit)
    return eligible, unknown, inactive


def _fk_set_null_one(
    source: Source, t: Table, cols_by_name: dict[str, Any], fk: dict[str, Any], position: int
) -> tuple[int, str | None, str | None, Hit | None]:
    """One foreign key's ``(eligible, unknown_reason, inactive_pg_reason, hit)``."""
    delete_set_null, update_set_null = _fk_set_null_rules(fk)
    fk_cols = fk["columns"]
    if not fk_cols or (not delete_set_null and not update_set_null):
        return 1, None, None, None
    state = _fk_nullability(cols_by_name, fk_cols)
    if state == "nullable":
        return 1, None, None, None
    if state == "unknown":
        return 0, f"{t['name']}: referencing column nullability is unknown.", None, None
    pg_unknown: str | None = None
    if source.dialect == "postgresql":
        delete_set_null, update_set_null, pg_unknown = _pg_set_null_actions(
            source, t, fk, position, delete_set_null, update_set_null
        )
        if not delete_set_null and not update_set_null:
            inactive = f"{t['name']} foreign key {_fk_label(fk, position)}: SET NULL trigger is inactive."
            return 0, pg_unknown, inactive, None
    return 1, pg_unknown, None, _fk_set_null_hit(source, t, fk, position, delete_set_null, update_set_null)


RULES = (
    Rule(
        RuleDefinition(
            "DB-SCHEMA-001",
            "Tables without a primary key",
            SCHEMA,
            "MEDIUM",
            "Detects application tables reported by the SQLAlchemy inspector with no primary key columns, excluding "
            "migration bookkeeping tables.",
            "Review whether a declared primary key fits this table's identity and consumers. No observed primary key "
            "does not prove unsafe data or a broken ORM/replication setup; empty catalog metadata can also reflect "
            "driver or privilege limitations.",
            "https://www.postgresql.org/docs/current/ddl-constraints.html#DDL-CONSTRAINTS-PRIMARY-KEYS",
        ),
        _missing_primary_key,
    ),
    Rule(
        RuleDefinition(
            "DB-SCHEMA-002",
            "Foreign-key access-path review",
            SCHEMA,
            "MEDIUM",
            "Identifies foreign keys with no observed ordinary index leading on the full child column set. Equality "
            "lookups permit any leading order when the access method supports it.",
            "Review parent-key updates/deletes and representative query plans before adding an index. Partial, prefix "
            "and special indexes need individual assessment; no table scan is proven.",
            "https://www.postgresql.org/docs/current/ddl-constraints.html#DDL-CONSTRAINTS-FK",
        ),
        _foreign_key_access_path,
    ),
    Rule(
        RuleDefinition(
            "DB-SCHEMA-003",
            "Exact duplicate index candidates",
            SCHEMA,
            "LOW",
            "Compares fully known ordinary index keys, direction, visibility (on MySQL/MariaDB InnoDB), uniqueness and "
            "reported dialect options. Prefixes, expressions, predicates and unknown definitions are not compared.",
            "Review both definitions, constraint dependencies, index hints and workload before considering removal. "
            "Even an exact structural duplicate does not prove workload-neutral removal.",
            "https://use-the-index-luke.com/sql/dml",
        ),
        _duplicate_index,
    ),
    Rule(
        RuleDefinition(
            "DB-SCHEMA-004",
            "Foreign key column type mismatch with the referenced column",
            SCHEMA,
            "MEDIUM",
            "Compares each foreign key column against the column it actually references, by the declared type the "
            "dialect renders (type family, width, precision/scale and length).",
            "Review whether the narrower child domain is intentional. It cannot represent every value the referenced "
            "declaration permits, but this does not prove invalid existing rows, a broken foreign key, or "
            "incompatible vendor coercions.",
            "https://dev.mysql.com/doc/refman/8.4/en/create-table-foreign-keys.html",
        ),
        _foreign_key_type_mismatch,
    ),
    Rule(
        RuleDefinition(
            "DB-SCHEMA-005",
            "Unique index duplicating a proven primary-key backing index",
            SCHEMA,
            "LOW",
            "Detects an ordinary unique index whose key columns, direction and visibility match the primary key's; "
            "on MySQL/MariaDB it compares against the catalog's PRIMARY InnoDB index.",
            "Review definitions, payload, constraint ownership and dependencies before considering removal. Matching "
            "primary-key columns alone is not evidence that an index is redundant.",
            "https://use-the-index-luke.com/sql/dml",
        ),
        _unique_index_duplicating_primary_key,
    ),
    Rule(
        RuleDefinition(
            "DB-SCHEMA-006",
            "Potential duplicate foreign-key definitions",
            SCHEMA,
            "LOW",
            "Compares exact qualified child-parent pairs plus the reported update/delete actions and deferrability.",
            "Review constraint definitions, match mode, enforcement, validation and dependencies. The inspector does "
            "not establish all these semantics; do not drop a constraint based only on structural overlap.",
            "https://www.postgresql.org/docs/current/ddl-constraints.html",
        ),
        _duplicate_foreign_key,
    ),
    Rule(
        RuleDefinition(
            "DB-SCHEMA-007",
            "Narrow auto-generated primary key",
            SCHEMA,
            "LOW",
            "Detects a single-column, auto-generated (autoincrement/identity/serial) primary key typed TINYINT or "
            "SMALLINT/INT2, regardless of how many rows the table currently has.",
            "Review whether the representable domain fits the intended bounded population. A deliberately small "
            "generated domain is valid. These type bounds do not predict generator headroom, time to exhaustion, or "
            "the number of rows ever inserted.",
            "https://www.postgresql.org/docs/current/datatype-numeric.html",
        ),
        _narrow_generated_primary_key,
    ),
    Rule(
        RuleDefinition(
            "DB-SCHEMA-011",
            "Foreign key specifies SET NULL on a NOT NULL column",
            SCHEMA,
            "HIGH",
            "Detects foreign keys declaring ON DELETE SET NULL or ON UPDATE SET NULL where all referencing child "
            "columns are NOT NULL, which guarantees a NOT NULL constraint failure when the referential action runs.",
            "Align the foreign-key action with the column nullability: either make the referencing column(s) nullable "
            "so SET NULL can succeed, or change the referential action to RESTRICT, NO ACTION or CASCADE.",
            "https://www.postgresql.org/docs/current/ddl-constraints.html#DDL-CONSTRAINTS-FK",
        ),
        _foreign_key_set_null_on_not_null_column,
    ),
)
