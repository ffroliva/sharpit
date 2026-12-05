"""Schema rules DB-SCHEMA-001..007 (port of BootUI's ``*Rule`` schema checks, 2.2.0) over the bounded catalog.

Each check reads one source's catalog (``sqla.inspect.catalog``: the connection's default schema) and returns its
findings, or why it could not look. A table whose index or column inventory was cut by a bound never yields a claim of
absence from that inventory.
"""

from __future__ import annotations

import itertools
from typing import Any, cast

from sharpit.engine.advisors.rules import RuleDefinition
from sharpit.engine.collectors.database_advisor.catalog import Hit, Outcome, Rule, Source, unreadable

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
_NON_TEMPORAL_BASES = frozenset(
    {
        "BIT",
        "BOOL",
        "BOOLEAN",
        "TINYINT",
        "SMALLINT",
        "MEDIUMINT",
        "INT",
        "INTEGER",
        "BIGINT",
        "REAL",
        "FLOAT",
        "DOUBLE",
        "NUMERIC",
        "DECIMAL",
        "DEC",
        "CHAR",
        "VARCHAR",
        "CHARACTER",
        "TEXT",
        "TINYTEXT",
        "MEDIUMTEXT",
        "LONGTEXT",
        "BINARY",
        "VARBINARY",
        "BLOB",
        "TINYBLOB",
        "MEDIUMBLOB",
        "LONGBLOB",
        "ENUM",
        "SET",
        "JSON",
    }
)
_GENERATED_EXTRA = ("STORED GENERATED", "VIRTUAL GENERATED", "PERSISTENT GENERATED")

Table = dict[str, Any]


def _where(source: Source, table: Table, suffix: str = "") -> str:
    return f"{source.name}/{table['name']}{suffix}"


def _identity(source: Source, table: Table, *parts: str) -> str:
    return "|".join((f"ds={source.name}", f"table={table['name']}", *parts))


def _plain(index: dict[str, Any]) -> bool:
    """An ordinary B-tree index: no partial predicate, no other access method."""
    options = index["options"]
    return options.get("postgresql_where", "None") == "None" and options.get("postgresql_using", "btree") == "btree"


def _sorting(index: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    raw = cast("dict[object, object]", index.get("column_sorting") or {})
    return tuple((str(k), str(v)) for k, v in sorted(raw.items()) if str(v) != "('asc',)")


def _fk_label(fk: dict[str, Any], position: int) -> str:
    return fk["name"] or f"fk#{position + 1}"


def _pairs(source: Source, table: Table, groups: dict[Any, list[str]], noun: str, part: str) -> list[Hit]:
    hits: list[Hit] = []
    for names in groups.values():
        for a, b in itertools.combinations(sorted(names), 2):
            hits.append(
                (
                    _where(source, table, f": {a}, {b}"),
                    f"Datasource `{source.name}`: table `{table['name']}` has {noun} `{a}` and `{b}` with the same "
                    "definition.",
                    _identity(source, table, f"{part}={a}", f"{part}={b}"),
                )
            )
    return hits


def _missing_primary_key(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    return [
        (
            _where(source, t),
            f"Datasource `{source.name}`: table `{t['name']}` has no primary key.",
            _identity(source, t),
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
                    _where(source, t, f"({listed})"),
                    f"Datasource `{source.name}`: foreign key `{_fk_label(fk, position)}` on `{t['name']}"
                    f"({listed})` has no index leading on its columns.",
                    _identity(source, t, f"fk={_fk_label(fk, position)}"),
                )
            )
    return hits


def _mysql_engines(source: Source) -> dict[str, str] | None:
    vendor = cast("dict[str, Any]", source.catalog.get("vendor") or {})
    engines = vendor.get("engines")
    if not isinstance(engines, dict):
        return None
    engines_dict = cast("dict[str, Any]", engines)
    if "error" in engines_dict or engines_dict.get("truncated"):
        return None
    found: dict[str, str] = {}
    for raw in cast("list[dict[str, Any]]", engines_dict.get("rows") or []):
        row = {str(k).lower(): v for k, v in raw.items()}
        tbl = row.get("tbl") if "tbl" in row else row.get("table_name")
        if tbl is not None:
            found[str(tbl)] = str(row.get("engine") or "").upper()
    return found


def _mysql_index_details(source: Source) -> dict[tuple[str, str], list[dict[str, Any]]] | str:
    vendor = cast("dict[str, Any]", source.catalog.get("vendor") or {})
    found = vendor.get("indexDetails")
    if not isinstance(found, dict):
        return "The indexDetails catalog was not read for this scan."
    found_dict = cast("dict[str, Any]", found)
    if "error" in found_dict:
        return f"The indexDetails catalog read failed: {found_dict['error']}"
    if found_dict.get("truncated"):
        return "The indexDetails catalog was truncated at the configured row bound."
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for raw in cast("list[dict[str, Any]]", found_dict.get("rows") or []):
        row = {str(k).lower(): v for k, v in raw.items()}
        tbl = row.get("table_name") if "table_name" in row else row.get("tbl")
        idx = row.get("index_name") if "index_name" in row else row.get("idx")
        if tbl is not None and idx is not None:
            grouped.setdefault((str(tbl), str(idx)), []).append(row)
    return grouped


def _mysql_visibility(row: dict[str, Any], dialect: str) -> bool | None:
    raw = row.get("ignored" if dialect == "mariadb" else "is_visible")
    text = str(raw).strip().upper() if raw is not None else ""
    if dialect == "mariadb":
        return False if text == "YES" else (True if text == "NO" else None)
    return True if text == "YES" else (False if text == "NO" else None)


def _mysql_non_temporal_ruled_out(table: Table, columns: list[str | None]) -> bool:
    if len(columns) < 2:
        return True
    cols_by_name = {str(c["name"]): str(c.get("type", "")) for c in table.get("columns", [])}
    for col_name in columns[-2:]:
        if col_name is None:
            continue
        raw_type = cols_by_name.get(col_name, "").strip().upper()
        base = raw_type.split("(", 1)[0].split(None, 1)[0] if raw_type else ""
        if base in _NON_TEMPORAL_BASES:
            return True
    return False


def _mysql_part_direction(
    row: dict[str, Any], expected_col: str | None, expected_seq: int, sorting: dict[object, object]
) -> str | None:
    seq = row.get("seq_in_index")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq != expected_seq:
        return None
    col = row.get("column_name") if "column_name" in row else row.get("col")
    if not isinstance(col, str) or not col.strip() or col != expected_col:
        return None
    expr = row.get("expression")
    if (expr is not None and str(expr).strip()) or row.get("sub_part") is not None:
        return None
    if "column_extra" in row:
        extra = row["column_extra"]
        if extra is None or any(tag in str(extra).upper() for tag in _GENERATED_EXTRA):
            return None
    collation = str(row.get("collation") or "").strip().upper()
    if collation not in ("A", "D"):
        return None
    if expected_col in sorting:
        sort_text = str(sorting[expected_col]).lower()
        if ("desc" in sort_text and collation != "D") or ("asc" in sort_text and collation != "A"):
            return None
    return collation


def _mysql_sorted_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    for row in rows:
        seq = row.get("seq_in_index")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            return None
    return sorted(rows, key=lambda r: int(r["seq_in_index"]))


def _mysql_index_excluded(rows: list[dict[str, Any]] | None, columns: list[str | None]) -> bool:
    if None in columns:
        return True
    if not rows:
        return False
    for row in rows:
        expr = row.get("expression")
        if (expr is not None and str(expr).strip()) or row.get("sub_part") is not None:
            return True
        idx_type = str(row.get("index_type") or "").strip().upper()
        if idx_type and idx_type != "BTREE":
            return True
        extra = row.get("column_extra")
        if extra is not None and any(tag in str(extra).upper() for tag in _GENERATED_EXTRA):
            return True
    return False


def _mysql_index_key(
    table: Table, ix: dict[str, Any], dialect: str, innodb: bool, rows: list[dict[str, Any]] | None
) -> tuple[str, Any]:
    columns = cast("list[str | None]", ix["columns"])
    if not innodb or not rows or len(rows) != len(columns) or not columns or None in columns:
        return "unknown", None
    ordered = _mysql_sorted_rows(rows)
    if ordered is None:
        return "unknown", None
    non_unique_vals = [r.get("non_unique") for r in ordered]
    if any(isinstance(v, bool) or not isinstance(v, int) or v not in (0, 1) for v in non_unique_vals):
        return "unknown", None
    if len(set(non_unique_vals)) != 1 or (non_unique_vals[0] == 0) != bool(ix["unique"]):
        return "unknown", None
    types = {str(r.get("index_type") or "").strip().upper() for r in ordered}
    if types != {"BTREE"}:
        return "unknown", None
    vis = [_mysql_visibility(r, dialect) for r in ordered]
    if vis[0] is None or len(set(vis)) != 1:
        return "unknown", None
    sorting = cast("dict[object, object]", ix.get("column_sorting") or {})
    dirs = [
        _mysql_part_direction(r, col, pos, sorting)
        for pos, (r, col) in enumerate(zip(ordered, columns, strict=True), start=1)
    ]
    if any(d is None for d in dirs):
        return "unknown", None
    if dialect == "mariadb" and bool(ix["unique"]) and not _mysql_non_temporal_ruled_out(table, columns):
        return "unknown", None
    return "comparable", (
        tuple(columns),
        bool(ix["unique"]),
        tuple(dirs),
        vis[0],
        "btree",
        tuple(sorted(ix["options"].items())),
    )


def _shares_key_shape(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return sorted(str(c or "") for c in left["columns"]) == sorted(str(c or "") for c in right["columns"])


def _duplicate_index_mysql(source: Source) -> Outcome:
    engines = _mysql_engines(source)
    details = _mysql_index_details(source)
    if isinstance(details, str):
        has_candidates = any(
            sum(1 for ix in t["indexes"] if ix["name"] not in ("PRIMARY", t.get("primaryKeyName"))) >= 2
            for t in source.tables
        )
        return details if has_candidates else "No comparable index pairs were observed."
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for t in source.tables:
        innodb = engines is not None and engines.get(t["name"]) == "INNODB"
        candidates = [ix for ix in t["indexes"] if ix["name"] not in ("PRIMARY", t.get("primaryKeyName"))]
        groups: dict[Any, list[str]] = {}
        statuses = [
            _mysql_index_key(t, ix, source.dialect, innodb, details.get((t["name"], ix["name"]))) for ix in candidates
        ]
        for ix, (status, key) in zip(candidates, statuses, strict=True):
            if status == "comparable":
                groups.setdefault(key, []).append(ix["name"])
        comparable_count = sum(len(names) for names in groups.values())
        eligible += comparable_count * (comparable_count - 1) // 2
        if any(
            st != "comparable"
            and (
                not innodb
                and len(candidates) >= 2
                or any(i != j and _shares_key_shape(ix, candidates[j]) for j in range(len(candidates)))
            )
            for i, (ix, (st, _)) in enumerate(zip(candidates, statuses, strict=True))
        ):
            unknown = unknown or f"{t['name']}: index comparison semantics are incomplete or unsupported."
        hits += _pairs(source, t, groups, "indexes", "index")
    if hits:
        return hits
    if unknown is not None:
        return unknown
    return "No comparable index pairs were observed." if eligible == 0 else []


def _duplicate_index(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    if source.dialect in _MYSQL_FAMILY:
        return _duplicate_index_mysql(source)
    hits: list[Hit] = []
    for t in source.tables:
        groups: dict[Any, list[str]] = {}
        for ix in t["indexes"]:
            if None not in ix["columns"]:  # an expression's definition is unknown, so it proves no equality
                key = (tuple(ix["columns"]), ix["unique"], _sorting(ix), tuple(sorted(ix["options"].items())))
                groups.setdefault(key, []).append(ix["name"])
        hits += _pairs(source, t, groups, "indexes", "index")
    return hits


def _fk_mismatches(
    source: Source, t: dict[str, Any], fk: dict[str, Any], position: int, own: dict[str, Any], referred: dict[str, Any]
) -> list[Hit]:
    hits: list[Hit] = []
    for child, target in zip(fk["columns"], fk["referredColumns"], strict=False):
        if child not in own or target not in referred:  # an unread side is unknown, never a mismatch
            continue
        child_type = _comparable_type(own[child]["type"], source.dialect)
        target_type = _comparable_type(referred[target]["type"], source.dialect)
        if child_type != target_type:
            hits.append(
                (
                    _where(source, t, f".{child}"),
                    f"Datasource `{source.name}`: `{t['name']}.{child}` is {child_type} but references "
                    f"`{fk['referredTable']}.{target}`, which is {target_type}.",
                    _identity(source, t, f"fk={_fk_label(fk, position)}", f"column={child}"),
                )
            )
    return hits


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
    for t in source.tables:
        own = {c["name"]: c for c in t["columns"]}
        for position, fk in enumerate(t["foreignKeys"]):
            parent = by_name.get(fk["referredTable"]) if fk["referredSchema"] is None else None
            referred = {c["name"]: c for c in parent["columns"]} if parent else {}
            hits += _fk_mismatches(source, t, fk, position, own, referred)
    return hits


def _pk_overlap_table(
    source: Source,
    table: Table,
    innodb: bool,
    details: dict[tuple[str, str], list[dict[str, Any]]],
) -> tuple[list[Hit], int, str | None]:
    if table["truncated"] or not table["primaryKey"]:
        return [], 0, None
    pk_name = table.get("primaryKeyName") or "PRIMARY"
    candidates = [
        ix
        for ix in table["indexes"]
        if ix["name"] not in (pk_name, "PRIMARY") and ix["unique"] and ix["columns"] == table["primaryKey"]
    ]
    if not candidates:
        return [], 0, None
    pk_rows = details.get((table["name"], pk_name)) or details.get((table["name"], "PRIMARY"))
    pk_ix: dict[str, Any] = {"name": pk_name, "columns": table["primaryKey"], "unique": True, "options": {}}
    pk_status, pk_key = _mysql_index_key(table, pk_ix, source.dialect, innodb, pk_rows)
    if pk_status != "comparable":
        return [], 0, f"{table['name']}: primary-key backing identity or full index semantics are unknown."
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for ix in candidates:
        ix_rows = details.get((table["name"], ix["name"]))
        if _mysql_index_excluded(ix_rows, ix["columns"]):
            continue
        ix_status, ix_key = _mysql_index_key(table, ix, source.dialect, innodb, ix_rows)
        if ix_status != "comparable":
            unknown = unknown or f"{table['name']} unique index {ix['name']} has unknown comparison semantics."
            continue
        eligible += 1
        if ix_key == pk_key:
            hits.append(
                (
                    _where(source, table, f".{ix['name']}"),
                    f"Datasource `{source.name}`: unique index `{ix['name']}` on `{table['name']}` has the same "
                    f"observed definition as primary-key backing index `{pk_name}`.",
                    _identity(source, table, f"index={ix['name']}"),
                )
            )
    return hits, eligible, unknown


def _pk_overlap_mysql(source: Source) -> Outcome:
    engines = _mysql_engines(source)
    details = _mysql_index_details(source)
    if isinstance(details, str):
        has_candidates = any(
            not t["truncated"]
            and t["primaryKey"]
            and any(ix["unique"] and ix["columns"] == t["primaryKey"] for ix in t["indexes"])
            for t in source.tables
        )
        return details if has_candidates else "No comparable primary-key overlap candidates were observed."
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for table in source.tables:
        innodb = engines is not None and engines.get(table["name"]) == "INNODB"
        t_hits, t_eligible, t_unknown = _pk_overlap_table(source, table, innodb, details)
        hits.extend(t_hits)
        eligible += t_eligible
        unknown = unknown or t_unknown
    if hits:
        return hits
    if unknown is not None:
        return unknown
    return "No comparable primary-key overlap candidates were observed." if eligible == 0 else []


def _unique_index_duplicating_primary_key(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    if source.dialect in _MYSQL_FAMILY:
        return _pk_overlap_mysql(source)
    # SQLAlchemy never lists the primary key's own index, so the constraint itself is the backing index
    return [
        (
            _where(source, table, f".{index['name']}"),
            f"Datasource `{source.name}`: unique index `{index['name']}` on `{table['name']}` repeats the primary "
            "key's columns.",
            _identity(source, table, f"index={index['name']}"),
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
            pairs = frozenset(zip(fk["columns"], fk["referredColumns"], strict=False))
            key = (fk["referredSchema"], fk["referredTable"], pairs, tuple(sorted(fk["options"].items())))
            groups.setdefault(key, []).append(_fk_label(fk, position))
        hits += _pairs(source, t, groups, "foreign keys", "fk")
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
                    _where(source, t, f".{key['name']}"),
                    f"Datasource `{source.name}`: generated primary key `{t['name']}.{key['name']}` is "
                    f"{key['type']}, a narrow domain.",
                    _identity(source, t, f"column={key['name']}"),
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
    return _where(source, t, f": {fk_name}"), text, _identity(source, t, f"fk={fk_name}")


def _foreign_key_set_null_on_not_null_column(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    hits: list[Hit] = []
    unknown: str | None = None
    for t in source.tables:
        table_unknown = _fk_set_null_table(source, t, hits)
        unknown = unknown or table_unknown
    return hits if hits or unknown is None else unknown


def _fk_set_null_table(source: Source, t: Table, hits: list[Hit]) -> str | None:
    """Appends the table's SET NULL hits to ``hits``; the unknown-nullability reason when one of its keys has one."""
    unknown: str | None = None
    cols_by_name = {c["name"]: c for c in t["columns"]}
    for position, fk in enumerate(t["foreignKeys"]):
        delete_set_null, update_set_null = _fk_set_null_rules(fk)
        fk_cols = fk["columns"]
        if not fk_cols or (not delete_set_null and not update_set_null):
            continue
        state = _fk_nullability(cols_by_name, fk_cols)
        if state == "unknown":
            unknown = f"{t['name']}: referencing column nullability is unknown."
        elif state == "not_null":
            hits.append(_fk_set_null_hit(source, t, fk, position, delete_set_null, update_set_null))
    return unknown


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
