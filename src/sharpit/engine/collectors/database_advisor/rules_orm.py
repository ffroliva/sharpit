"""ORM mapping rules DB-HIB-002..014 and DB-SQLA-001 on SQLAlchemy models.

``facts(models)`` reads the tables behind ``install(models=...)`` once, through ``engine/models.py``'s configured-gate:
an unconfigured registry yields a skip reason and no mapper attribute that would configure it is touched (sharpit
never calls ``configure_mappers()``). Relationship metadata is read separately for DB-SQLA-001 and each mapper is
isolated from relationship read errors. Schema checks compare declared tables with one source's catalog.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import Any, cast

from sharpit.engine.advisors.rules import RuleDefinition, Severity
from sharpit.engine.collectors.database_advisor.catalog import (
    Hit,
    NotApplicable,
    NoTargets,
    Outcome,
    Rule,
    Source,
    settled,
    unreadable,
)
from sharpit.engine.collectors.database_advisor.enforcement import fk_enforcement
from sharpit.engine.collectors.database_advisor.orm_sequences import declared_sequence, missing_sequence
from sharpit.engine.models import lazy_strategy, mappers_configured, qualified, registries

ORM = "ORM mapping"
NO_MODELS = NotApplicable(
    "No models were passed to sharpit.install(models=...), so the ORM rules have nothing to compare."
)
NO_REGISTRY = "models= holds no declarative base or registry, so the ORM rules have nothing to compare."
UNCONFIGURED = (
    "The SQLAlchemy mappers are not configured yet, so the ORM rules did not read them (sharpit never calls "
    "configure_mappers()). Run the checks again once the application has used its models."
)
NOT_READ = "The ORM declarations were not read for this scan."
CUT = "The table inventory was cut by a scan bound, so a declared table cannot be called missing."
NOTHING_MATCHED = NoTargets("No declared table was found in the observed schema, so no column could be compared.")
_CHAR_SIZE = re.compile(r"CHAR[A-Z ]*\((\d+)\)")
_DECIMAL = re.compile(r"^(?:NUMERIC|DECIMAL)\((\d+)(?:,\s*(\d+))?\)")
_ORDINARY_METHODS = frozenset({"btree", "b-tree", "normal", "clustered"})
_NO_DECLARED_INDEXES = NoTargets("No declared table index was found on the mapped models.")
_NO_JOIN_NULLABILITIES = NoTargets(
    "No non-nullable owning to-one relationship join column was found on the mapped models."
)
_NO_ENUM_COLUMNS = NoTargets("No bounded character column backed by a declared Enum was found.")
_MAX_INT32 = 2_147_483_647

Table = dict[str, Any]


# --- the declared side -------------------------------------------------------------------------------------------


def facts(models: tuple[object, ...]) -> dict[str, Any]:
    """The declared tables behind ``models`` as plain dicts, or ``{"skipped": reason}``."""
    if not models:
        return {"skipped": NO_MODELS, "known_absent": True, "errors": [NO_MODELS]}
    found, warnings = registries(models)
    if not found:
        reason = f"{NO_REGISTRY} ({'; '.join(warnings)})" if warnings else NO_REGISTRY
        return {"skipped": reason, "known_absent": False, "errors": [reason]}
    tables: dict[int, Table] = {}
    relationships: list[dict[str, Any]] = []
    relationship_keys: set[tuple[str, str]] = set()
    errors: list[str] = []
    for registry in found:
        try:
            registry_facts = _registry_facts(registry)
        except Exception as exc:  # noqa: BLE001 - unreadable models skip the ORM rules; never fail the scan
            reason = f"The models could not be read ({type(exc).__name__})."
            return {"skipped": reason, "known_absent": False, "errors": [reason]}
        if registry_facts is None:
            return {"skipped": UNCONFIGURED, "known_absent": True, "errors": [UNCONFIGURED]}
        registry_tables, registry_relationships, registry_errors = registry_facts
        tables.update(registry_tables)
        errors.extend(registry_errors)
        for relationship in registry_relationships:
            key = (relationship["class"], relationship["key"])
            if key not in relationship_keys:
                relationship_keys.add(key)
                relationships.append(relationship)
    return {"tables": list(tables.values()), "relationships": relationships, "known_absent": False, "errors": errors}


def _is_inheritance_mapper(mapper: Any, inherited_ids: set[int]) -> bool:
    return (
        mapper.inherits is not None
        or id(mapper) in inherited_ids
        or getattr(mapper, "polymorphic_on", None) is not None
    )


def _join_nullability_items(mapper: Any, table: Any) -> list[dict[str, Any]]:
    cls = mapper.class_
    items: list[dict[str, Any]] = []
    for rel in mapper.relationships:
        direction = getattr(getattr(rel, "direction", None), "name", None)
        if rel.secondary is not None or direction != "MANYTOONE" or rel.uselist is not False:
            continue
        innerjoin = bool(getattr(rel, "innerjoin", False))
        non_null = [
            str(col.name)
            for col in getattr(rel, "local_columns", ())
            if getattr(col, "table", None) is table
            and isinstance(getattr(col, "name", None), str)
            and (innerjoin or not bool(col.nullable))
        ]
        if non_null:
            items.append({"class": qualified(cls), "display": cls.__qualname__, "key": rel.key, "columns": non_null})
    return items


def _record_join_nullabilities(declared_table: Table, items: list[dict[str, Any]]) -> None:
    if not items:
        return
    declared_table["joinNullabilities"].extend(items)
    owned = {col.lower() for item in items for col in item["columns"]}
    for column in declared_table["columns"]:
        if column["name"].lower() in owned:
            column["joinNullabilityOwned"] = True


def _registry_facts(registry: Any) -> tuple[dict[int, Table], list[dict[str, Any]], list[str]] | None:
    mappers = list(registry.mappers)
    if not mappers_configured(registry, mappers):
        return None
    inherited_ids = {id(mapper.inherits) for mapper in mappers if mapper.inherits is not None}
    tables: dict[int, Table] = {}
    relationships: list[dict[str, Any]] = []
    errors: list[str] = []
    for mapper in mappers:
        table = mapper.local_table
        is_table = type(table).__name__ == "Table"
        if is_table and id(table) not in tables:
            tables[id(table)] = _declared(table)
        try:
            relationships.extend(_relationship_items(mapper))
            if is_table and not _is_inheritance_mapper(mapper, inherited_ids):
                _record_join_nullabilities(tables[id(table)], _join_nullability_items(mapper, table))
        except Exception as exc:  # noqa: BLE001 - one unreadable mapper does not hide other ORM facts
            errors.append(f"A mapper's relationships could not be read ({type(exc).__name__}).")
    return tables, relationships, errors


def _relationship_items(mapper: Any) -> list[dict[str, Any]]:
    cls = mapper.class_
    return [
        {
            "class": qualified(cls),
            "display": cls.__qualname__,
            "declared_on": qualified(_relationship_declarer(mapper, relationship)),
            "key": relationship.key,
            "lazy": relationship.lazy,
            "strategy": lazy_strategy(relationship.lazy),
            "uselist": relationship.uselist,
        }
        for relationship in mapper.relationships
    ]


def _relationship_declarer(mapper: Any, relationship: Any) -> Any:
    owner = mapper
    while (
        owner.inherits is not None
        and relationship.key in owner.inherits.relationships
        and owner.relationships[relationship.key] is owner.inherits.relationships[relationship.key]
    ):
        owner = owner.inherits
    return owner.class_


def _lazy_declaration(value: object) -> str:
    return f'"{value}"' if isinstance(value, str) else repr(value)


def _is_numeric(column_type: Any) -> bool:
    names = {c.__name__ for c in type(column_type).__mro__}
    return "Numeric" in names and "Float" not in names


def _enum_facts(column_type: Any) -> tuple[str | None, int | None, bool]:
    names = {c.__name__ for c in type(column_type).__mro__}
    if "Enum" not in names or "TypeDecorator" in names:
        return None, None, False
    raw: Any = getattr(column_type, "enums", None)
    if not isinstance(raw, (list, tuple)):
        return None, None, True
    values = cast("list[object] | tuple[object, ...]", raw)
    if not values:
        return None, None, False
    if not all(isinstance(v, str) for v in values):
        return None, None, True
    longest = max(cast("list[str]", list(values)), key=len)
    return (longest, len(longest), False) if longest else (None, None, False)


def _declared_column(column: Any) -> dict[str, Any]:
    kind = column.type
    numeric = _is_numeric(kind)
    length = getattr(kind, "length", None)
    enum_max_value, enum_max_length, enum_unreadable = _enum_facts(kind)
    return {
        "name": column.name,
        "nullable": bool(column.nullable),
        "primaryKey": bool(column.primary_key),
        "length": length if isinstance(length, int) and length > 0 else None,
        "precision": kind.precision if numeric and isinstance(kind.precision, int) else None,
        "scale": (kind.scale or 0) if numeric else None,
        "identity": column.identity is not None or column.autoincrement is True,
        "enumMaxValue": enum_max_value,
        "enumMaxLength": enum_max_length,
        "enumUnreadable": enum_unreadable,
        "sequence": declared_sequence(column),
    }


def _declared_index_part(expr: Any) -> dict[str, Any] | None:
    expr_type = type(expr).__name__
    if expr_type in ("Column", "ColumnClause") and isinstance(getattr(expr, "name", None), str):
        return {"name": str(expr.name), "ascending": None}
    if expr_type != "UnaryExpression":
        return None
    mod = getattr(getattr(expr, "modifier", None), "__name__", None)
    if mod not in ("asc_op", "desc_op"):
        return None
    element: Any = getattr(expr, "element", None)
    el_type = type(element).__name__
    if el_type in ("Column", "ColumnClause") and isinstance(getattr(element, "name", None), str):
        return {"name": str(element.name), "ascending": mod == "asc_op"}
    if el_type == "_textual_label_reference" and isinstance(getattr(element, "element", None), str):
        return {"name": str(element.element), "ascending": mod == "asc_op"}
    return None


def _is_specialized_declared_index(item: Any) -> bool:
    raw_options: Any = getattr(item, "dialect_options", None)
    dialect_options = cast(Table, raw_options) if isinstance(raw_options, dict) else {}
    for opts in dialect_options.values():
        if not hasattr(opts, "get"):
            continue
        if opts.get("where") is not None:
            return True
        using = opts.get("using")
        if isinstance(using, str) and using.strip() and using.strip().lower() not in _ORDINARY_METHODS:
            return True
    return False


def _declared_indexes(table: Any) -> list[dict[str, Any]]:
    declared: list[dict[str, Any]] = []
    for item in table.indexes:
        if type(item).__name__ != "Index" or _is_specialized_declared_index(item):
            continue
        raw_exprs = list(getattr(item, "expressions", ())) or list(item.columns)
        parts = [_declared_index_part(expr) for expr in raw_exprs]
        if parts and all(part is not None for part in parts):
            declared.append(
                {
                    "name": item.name if isinstance(item.name, str) else None,
                    "unique": bool(item.unique),
                    "columns": [part for part in parts if part is not None],
                }
            )
    declared.sort(key=lambda ix: (ix["name"] or "", tuple(c["name"] for c in ix["columns"]), ix["unique"]))
    return declared


def _declared(table: Any) -> Table:
    # Column(unique=True) is a UniqueConstraint on the table, so constraints and unique indexes cover every form
    unique_constraints = [
        [column.name for column in item.columns]
        for item in table.constraints
        if type(item).__name__ == "UniqueConstraint"
    ]
    uniques = {
        tuple(column.name for column in item.columns): None
        for item in (*table.constraints, *table.indexes)
        if type(item).__name__ == "UniqueConstraint" or (type(item).__name__ == "Index" and item.unique)
    }
    foreign_keys: list[dict[str, Any]] = []
    for constraint in table.foreign_key_constraints:
        targets = [str(element.target_fullname).rsplit(".", 2) for element in constraint.elements]
        foreign_keys.append(
            {
                "columns": [element.parent.name for element in constraint.elements],
                "referredTable": targets[0][-2] if len(targets[0]) > 1 else "",
                "referredColumns": [target[-1] for target in targets],
            }
        )
    return {
        "name": table.name,
        "schema": table.schema,
        "columns": [_declared_column(column) for column in table.columns],
        "uniques": [list(columns) for columns in uniques],
        "uniqueConstraints": unique_constraints,
        "indexes": _declared_indexes(table),
        "foreignKeys": foreign_keys,
        "joinNullabilities": [],
    }


# --- comparison helpers ------------------------------------------------------------------------------------------


def _declared_tables(source: Source) -> list[Table] | str:
    if (reason := unreadable(source)) is not None:
        return reason
    declared = source.catalog.get("orm")
    if declared is None:
        return NOT_READ
    if "skipped" in declared:
        return declared["skipped"]
    return [t for t in declared["tables"] if t["schema"] is None]


def _pairs(source: Source) -> list[tuple[Table, Table]] | str:
    """(declared, observed) per declared table found in the catalog."""
    declared = _declared_tables(source)
    if isinstance(declared, str):
        return declared
    observed = {t["name"].lower(): t for t in source.tables}
    pairs = [(d, observed[d["name"].lower()]) for d in declared if d["name"].lower() in observed]
    return pairs or NOTHING_MATCHED


def _columns(declared: Table, observed: Table) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    by_name = {c["name"].lower(): c for c in observed["columns"]}
    for column in declared["columns"]:
        if (found := by_name.get(column["name"].lower())) is not None:
            yield column, found


def _column_hit(source: Source, table: Table, column: dict[str, Any], text: str) -> Hit:
    where = f"{table['name']}.{column['name']}"
    return (
        f"{source.name}/{where}",
        f"Datasource `{source.name}`: column `{where}` {text}",
        f"ds={source.name}|table={table['name']}|column={column['name']}",
    )


def _per_column(source: Source, judge: Callable[[dict[str, Any], dict[str, Any]], str | None]) -> Outcome:
    pairs = _pairs(source)
    if isinstance(pairs, str):
        return pairs
    return [
        _column_hit(source, declared, column, text)
        for declared, observed in pairs
        for column, physical in _columns(declared, observed)
        if (text := judge(column, physical)) is not None
    ]


# --- the checks --------------------------------------------------------------------------------------------------


def _missing_table(source: Source) -> Outcome:
    declared = _declared_tables(source)
    if isinstance(declared, str):
        return declared
    if source.catalog.get("truncated") or not source.catalog.get("complete"):
        return CUT
    observed = {t["name"].lower() for t in source.tables}
    return [
        (
            f"{source.name}/{t['name']}",
            f"Datasource `{source.name}`: declared table `{t['name']}` was not found in the observed schema.",
            f"ds={source.name}|table={t['name']}",
        )
        for t in declared
        if t["name"].lower() not in observed
    ]


def _nullability(column: dict[str, Any], physical: dict[str, Any]) -> str | None:
    if column["primaryKey"] or column["nullable"] or column.get("joinNullabilityOwned") or not physical["nullable"]:
        return None
    return "is declared NOT NULL but the database allows NULL."


def _length(column: dict[str, Any], physical: dict[str, Any]) -> str | None:
    size = _CHAR_SIZE.search(physical["type"])
    if column["length"] is None or size is None or column["length"] <= int(size.group(1)):
        return None
    return f"is declared with length {column['length']} but the database column holds {size.group(1)}."


def _precision(column: dict[str, Any], physical: dict[str, Any]) -> str | None:
    bounded = _DECIMAL.match(physical["type"])
    if not column["precision"] or bounded is None:
        return None
    precision, scale = int(bounded.group(1)), int(bounded.group(2) or 0)
    wider_scale = column["scale"] > scale
    wider_digits = column["precision"] - column["scale"] > precision - scale
    if not (wider_scale or wider_digits):
        return None
    return (
        f"is declared NUMERIC({column['precision']}, {column['scale']}) but the database column is "
        f"NUMERIC({precision}, {scale})."
    )


def _identity(column: dict[str, Any], physical: dict[str, Any]) -> str | None:
    if not column["identity"] or physical["autoincrement"]:
        return None
    return "is declared database-generated (Identity or autoincrement=True) but the database does not generate it."


def _missing_column(source: Source) -> Outcome:
    pairs = _pairs(source)
    if isinstance(pairs, str):
        return pairs
    hits: list[Hit] = []
    for declared, observed in pairs:
        if observed["truncated"]:
            continue  # a cut column inventory proves no absence
        names = {c["name"].lower() for c in observed["columns"]}
        hits += [
            _column_hit(source, declared, c, "is declared but was not found in the observed table.")
            for c in declared["columns"]
            if c["name"].lower() not in names
        ]
    return hits


def _key_hit(source: Source, table: Table, columns: list[str], text: str, kind: str) -> Hit:
    where = f"{table['name']}({', '.join(columns)})"
    return (
        f"{source.name}/{where}",
        f"Datasource `{source.name}`: `{where}` {text}",
        f"ds={source.name}|table={table['name']}|{kind}={','.join(columns)}",
    )


def _enforced(observed: Table, columns: list[str]) -> bool:
    wanted = {c.lower() for c in columns}
    keys = [observed["primaryKey"]] + [i["columns"] for i in observed["indexes"] if i["unique"]]
    return any(key and None not in key and {c.lower() for c in key} <= wanted for key in keys)


def _missing_unique(source: Source) -> Outcome:
    if source.dialect == "sqlite":
        return NotApplicable("The SQLite inspector does not list the indexes behind UNIQUE constraints.")
    pairs = _pairs(source)
    if isinstance(pairs, str):
        return pairs
    return [
        _key_hit(source, declared, columns, "is declared unique but no observed key enforces it.", "unique")
        for declared, observed in pairs
        if not observed["truncated"]
        for columns in declared["uniques"]
        if not _enforced(observed, columns)
    ]


def _fk_matches(found: dict[str, Any], fk: dict[str, Any]) -> bool:
    return (
        [c.lower() for c in found["columns"]] == [c.lower() for c in fk["columns"]]
        and found["referredTable"].lower() == fk["referredTable"].lower()
        and [c.lower() for c in found["referredColumns"]] == [c.lower() for c in fk["referredColumns"]]
    )


def _has_fk(source: Source, observed: Table, fk: dict[str, Any]) -> bool | str:
    reason: str | None = None
    for found in observed["foreignKeys"]:
        if not _fk_matches(found, fk):
            continue
        enforced = fk_enforcement(source, observed, found)
        if enforced is True:
            return True
        reason = (
            "A matching physical foreign-key definition is reported disabled/not enforced."
            if enforced is False
            else "A matching physical foreign-key definition is observed, but enforcement is unknown."
        )
    return False if reason is None else reason


def _missing_foreign_key(source: Source) -> Outcome:
    pairs = _pairs(source)
    if isinstance(pairs, str):
        return pairs
    hits: list[Hit] = []
    unknown: str | None = None
    for declared, observed in pairs:
        for fk in declared["foreignKeys"]:
            status = _has_fk(source, observed, fk)
            if isinstance(status, str):
                unknown = unknown or status
            elif not status:
                hits.append(
                    _key_hit(
                        source,
                        declared,
                        fk["columns"],
                        f"declares a foreign key to `{fk['referredTable']}` that the database does not have.",
                        "fk",
                    )
                )
    return settled(hits, unknown)


def _generated_identity(source: Source) -> Outcome:
    if source.dialect not in ("postgresql", "mysql", "mariadb"):
        reason = f"Database-side generation is only read on PostgreSQL, MySQL and MariaDB, not {source.dialect}."
        return NotApplicable(reason)
    return _per_column(source, _identity)


def _owned_by_unique_constraint(declared: Table, declared_ix: dict[str, Any]) -> bool:
    if not declared_ix["unique"]:
        return False
    wanted = [c["name"].lower() for c in declared_ix["columns"]]
    return any([col.lower() for col in uc] == wanted for uc in declared.get("uniqueConstraints", ()))


def _vendor_dict(source: Source) -> dict[str, Any]:
    raw = source.catalog.get("vendor")
    return cast(Table, raw) if isinstance(raw, dict) else {}


def _index_options(ix: dict[str, Any]) -> dict[str, Any]:
    raw = ix.get("options")
    return cast(Table, raw) if isinstance(raw, dict) else {}


def _broken_or_invisible_names(source: Source, table_name: str) -> set[str]:
    vendor = _vendor_dict(source)
    target = table_name.lower()
    names: set[str] = set()
    for fact in ("invalidIndexes", "invisible"):
        entry = vendor.get(fact)
        if not isinstance(entry, dict) or "error" in entry:
            continue
        rows = cast("list[Table]", cast(Table, entry).get("rows") or [])
        for row in rows:
            if str(row.get("tbl", "")).lower() == target and row.get("idx"):
                names.add(str(row["idx"]).lower())
    return names


def _index_broken_or_invisible(ix: dict[str, Any], broken: set[str]) -> bool:
    if str(_index_options(ix).get("postgresql_invalid", "")).lower() == "true":
        return True
    name = ix.get("name")
    return isinstance(name, str) and name.lower() in broken


def _index_partial(ix: dict[str, Any]) -> bool:
    return str(_index_options(ix).get("postgresql_where", "None")) != "None"


def _index_method_unsupported(ix: dict[str, Any]) -> bool:
    using = str(_index_options(ix).get("postgresql_using", "")).strip().lower()
    return bool(using) and using not in _ORDINARY_METHODS


def _mysql_column_direction(source: Source, table_name: str, index_name: str | None, col_name: str) -> bool | None:
    if not index_name:
        return None
    entry = _vendor_dict(source).get("indexDetails")
    if not isinstance(entry, dict) or "error" in entry:
        return None
    tbl_low, idx_low, col_low = table_name.lower(), index_name.lower(), col_name.lower()
    rows = cast("list[Table]", cast(Table, entry).get("rows") or [])
    for raw in rows:
        row = {str(k).lower(): v for k, v in raw.items()}
        if _mysql_row_matches(row, tbl_low, idx_low, col_low):
            return _mysql_direction(row)
    return None


def _mysql_row_matches(row: dict[str, Any], table: str, index: str, column: str) -> bool:
    return (
        str(row.get("table_name", "")).lower() == table
        and str(row.get("index_name", "")).lower() == index
        and str(row.get("column_name", "")).lower() == column
    )


def _mysql_direction(row: dict[str, Any]) -> bool | None:
    collation = str(row.get("collation") or "").strip().upper()
    if collation == "A":
        return True
    if collation == "D":
        return False
    return None


def _observed_direction(source: Source, table_name: str, ix: dict[str, Any], col_name: str) -> bool | None:
    raw_sorting = ix.get("column_sorting")
    sorting = cast("dict[object, object]", raw_sorting) if isinstance(raw_sorting, dict) else {}
    col_low = col_name.lower()
    for key, value in sorting.items():
        if str(key).lower() == col_low:
            text = str(value).lower()
            if "desc" in text:
                return False
            if "asc" in text:
                return True
    if source.dialect in ("mysql", "mariadb"):
        return _mysql_column_direction(source, table_name, ix.get("name"), col_name)
    return True if source.dialect == "postgresql" else None


def _pk_covers_index(observed: Table, resolved: list[str], declared_cols: list[dict[str, Any]]) -> bool:
    pk = observed["primaryKey"]
    if len(pk) < len(resolved):
        return False
    return all(
        pk[i].lower() == resolved[i].lower() and declared_cols[i]["ascending"] is not False
        for i in range(len(resolved))
    )


def _leading_columns_match(cols: list[str | None], resolved: list[str]) -> bool:
    if len(cols) < len(resolved):
        return False
    prefix = cols[: len(resolved)]
    return all(c is not None and c.lower() == resolved[i].lower() for i, c in enumerate(prefix))


def _observed_index_matches(
    source: Source,
    observed: Table,
    ix: dict[str, Any],
    resolved: list[str],
    declared_cols: list[dict[str, Any]],
    broken: set[str],
) -> bool:
    if _index_partial(ix) or _index_method_unsupported(ix) or _index_broken_or_invisible(ix, broken):
        return False
    cols = ix["columns"]
    if not _leading_columns_match(cols, resolved):
        return False
    for i, dcol in enumerate(declared_cols):
        if dcol["ascending"] is not None:
            actual = _observed_direction(source, observed["name"], ix, cols[i])
            if actual != dcol["ascending"]:
                return False
    return True


def _already_flagged_index(ix: dict[str, Any], resolved: list[str], broken: set[str]) -> bool:
    return _index_broken_or_invisible(ix, broken) and _leading_columns_match(ix["columns"], resolved)


def _uncertain_index(
    source: Source,
    observed: Table,
    ix: dict[str, Any],
    resolved: list[str],
    declared_cols: list[dict[str, Any]],
    broken: set[str],
) -> bool:
    if _index_partial(ix) or _index_broken_or_invisible(ix, broken):
        return False
    cols = ix["columns"]
    if not cols:
        return True
    limit = min(len(cols), len(resolved))
    if any(cols[i] is not None and cols[i].lower() != resolved[i].lower() for i in range(limit)):
        return False
    if len(cols) < len(resolved):
        return any(c is None for c in cols)
    if any(c is None for c in cols) or _index_method_unsupported(ix):
        return True
    return _leading_columns_match(cols, resolved) and any(
        dcol["ascending"] is not None and _observed_direction(source, observed["name"], ix, cols[i]) is None
        for i, dcol in enumerate(declared_cols)
    )


def _index_hit(source: Source, table: Table, declared_ix: dict[str, Any], resolved: list[str]) -> Hit:
    where = f"{table['name']}({', '.join(resolved)})"
    name = declared_ix.get("name")
    label = f"`{name}` " if name else ""
    kind = "unique index" if declared_ix["unique"] else "index"
    extra: list[str] = [f"ds={source.name}", f"table={table['name']}"]
    if name:
        extra.append(f"index={name}")
    if declared_ix["unique"]:
        extra.append("unique=true")
    for col, dcol in zip(resolved, declared_ix["columns"], strict=True):
        asc = dcol["ascending"]
        suffix = ""
        if asc is not None:
            suffix = ":asc" if asc else ":desc"
        extra.append(f"indexcolumn={col}{suffix}")
    return (
        f"{source.name}/{where}",
        f"Datasource `{source.name}`: declared {kind} {label}on `{where}` has no matching physical index observed.",
        "|".join(extra),
    )


def _check_one_declared_index(
    source: Source,
    declared: Table,
    observed: Table,
    declared_ix: dict[str, Any],
    broken: set[str],
) -> tuple[int, Hit | None, str | None]:
    by_name = {c["name"].lower(): c["name"] for c in observed["columns"]}
    resolved = [by_name[col["name"].lower()] for col in declared_ix["columns"] if col["name"].lower() in by_name]
    if len(resolved) != len(declared_ix["columns"]):
        return 0, None, f"Table `{declared['name']}`: declared index column was not found in the observed columns."
    if declared_ix["unique"]:
        if _enforced(observed, resolved):
            return 1, None, None
        if source.dialect == "sqlite":
            return 0, None, "The SQLite inspector does not establish complete uniqueness coverage for unique indexes."
        return 1, _index_hit(source, declared, declared_ix, resolved), None
    declared_cols = declared_ix["columns"]
    if _pk_covers_index(observed, resolved, declared_cols) or any(
        _observed_index_matches(source, observed, ix, resolved, declared_cols, broken) for ix in observed["indexes"]
    ):
        return 1, None, None
    if any(_already_flagged_index(ix, resolved, broken) for ix in observed["indexes"]):
        return 1, None, None
    if any(_uncertain_index(source, observed, ix, resolved, declared_cols, broken) for ix in observed["indexes"]):
        return 0, None, f"Table `{declared['name']}`: index metadata does not establish coverage for declared index."
    return 1, _index_hit(source, declared, declared_ix, resolved), None


def _missing_declared_index(source: Source) -> Outcome:
    pairs = _pairs(source)
    if isinstance(pairs, str):
        return pairs
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for declared, observed in pairs:
        pair_hits, pair_eligible, reason = _check_declared_table_indexes(source, declared, observed)
        hits.extend(pair_hits)
        eligible += pair_eligible
        if reason is not None:
            unknown = unknown or reason
    return settled(hits, unknown) or ([] if eligible else _NO_DECLARED_INDEXES)


def _check_declared_table_indexes(
    source: Source, declared: Table, observed: Table
) -> tuple[list[Hit], int, str | None]:
    candidates = [
        ix for ix in declared.get("indexes", ()) if ix["columns"] and not _owned_by_unique_constraint(declared, ix)
    ]
    if not candidates:
        return [], 0, None
    if observed["truncated"]:
        return [], 0, CUT
    broken = _broken_or_invisible_names(source, observed["name"])
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for declared_ix in candidates:
        counted, hit, reason = _check_one_declared_index(source, declared, observed, declared_ix, broken)
        eligible += counted
        if hit is not None:
            hits.append(hit)
        if reason is not None:
            unknown = unknown or reason
    return hits, eligible, unknown


def _join_nullability_hit(source: Source, table: Table, item: dict[str, Any], col_name: str) -> Hit:
    where = f"{table['name']}.{col_name}"
    return (
        f"{source.name}/{where}",
        f"Datasource `{source.name}`: relationship `{item['display']}.{item['key']}` declares join column `{where}` "
        "as non-nullable (nullable=False or innerjoin=True), while the observed column allows NULL.",
        f"ds={source.name}|table={table['name']}|attribute={item['class']}.{item['key']}|column={col_name}",
    )


def _join_column_nullability(source: Source) -> Outcome:
    pairs = _pairs(source)
    if isinstance(pairs, str):
        return pairs
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for declared, observed in pairs:
        pair_hits, pair_eligible, reason = _check_table_join_nullabilities(source, declared, observed)
        hits.extend(pair_hits)
        eligible += pair_eligible
        if reason is not None:
            unknown = unknown or reason
    return settled(hits, unknown) or ([] if eligible else _NO_JOIN_NULLABILITIES)


def _check_table_join_nullabilities(
    source: Source, declared: Table, observed: Table
) -> tuple[list[Hit], int, str | None]:
    by_name = {c["name"].lower(): c for c in observed["columns"]}
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for item in declared.get("joinNullabilities", ()):
        for col_name in item["columns"]:
            physical = by_name.get(col_name.lower())
            if physical is None:
                unknown = unknown or f"Table `{declared['name']}`: join column `{col_name}` was not observed."
                continue
            if physical.get("nullable") is None:
                unknown = unknown or f"Table `{declared['name']}`: physical join-column nullability is unknown."
                continue
            eligible += 1
            if physical["nullable"] is True:
                hits.append(_join_nullability_hit(source, declared, item, col_name))
    return hits, eligible, unknown


def _bounded_char_length(type_text: str) -> int | None:
    upper = type_text.strip().upper()
    if any(token in upper for token in ("TEXT", "CLOB", "MAX")):
        return None
    if upper in ("ENUM", "SET") or upper.startswith(("ENUM(", "SET(")):
        return None
    match = _CHAR_SIZE.search(upper)
    if match is None:
        return None
    size = int(match.group(1))
    return None if size == _MAX_INT32 else size


def _check_one_enum_column(
    source: Source, declared: Table, column: dict[str, Any], physical: dict[str, Any] | None
) -> tuple[int, Hit | None, str | None]:
    if physical is None:
        return 0, None, f"Table `{declared['name']}`: enum column `{column['name']}` was not observed."
    size = _bounded_char_length(str(physical["type"]))
    if size is None:
        return 0, None, None
    if size <= 0:
        return 0, None, f"Table `{declared['name']}`: no positively bounded character-column size is known."
    if column.get("enumUnreadable"):
        return 0, None, f"Table `{declared['name']}`: enum stored values for `{column['name']}` could not be read."
    max_len = int(column["enumMaxLength"])
    if size < max_len:
        msg = (
            f"is Enum with value `{column['enumMaxValue']}` (length {max_len}), which exceeds physical column "
            f"({physical['type']}); persisting that value will fail or truncate."
        )
        return 1, _column_hit(source, declared, column, msg), None
    return 1, None, None


def _enum_value_length(source: Source) -> Outcome:
    pairs = _pairs(source)
    if isinstance(pairs, str):
        return pairs
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for declared, observed in pairs:
        pair_hits, pair_eligible, reason = _check_table_enum_values(source, declared, observed)
        hits.extend(pair_hits)
        eligible += pair_eligible
        if reason is not None:
            unknown = unknown or reason
    return settled(hits, unknown) or ([] if eligible else _NO_ENUM_COLUMNS)


def _check_table_enum_values(source: Source, declared: Table, observed: Table) -> tuple[list[Hit], int, str | None]:
    by_name = {c["name"].lower(): c for c in observed["columns"]}
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for column in declared["columns"]:
        if not column.get("enumUnreadable") and column.get("enumMaxLength") is None:
            continue
        counted, hit, reason = _check_one_enum_column(source, declared, column, by_name.get(column["name"].lower()))
        eligible += counted
        if hit is not None:
            hits.append(hit)
        if reason is not None:
            unknown = unknown or reason
    return hits, eligible, unknown


def _missing_sequence(source: Source) -> Outcome:
    pairs = _pairs(source)
    return pairs if isinstance(pairs, str) else missing_sequence(source, pairs)


def _joined_collections(source: Source) -> Outcome:
    if (reason := unreadable(source)) is not None:
        return reason
    orm = source.catalog.get("orm")
    if orm is None:
        return NOT_READ
    if "skipped" in orm:
        return orm["skipped"]
    findings = [
        (
            f"{item['class']}.{item['key']}",
            f"Relationship `{item['display']}.{item['key']}` is a collection mapped with "
            f"lazy={_lazy_declaration(item['lazy'])}."
            + (f" (declared on <{item['declared_on']}>)" if item["declared_on"] != item["class"] else ""),
            f"model={item['class']}|relationship={item['key']}",
        )
        for item in orm.get("relationships", [])
        if item["uselist"] is True and item["strategy"] == "joined"
    ]
    if findings:
        return findings
    errors = orm.get("errors", [])
    return "; ".join(errors) if errors else findings


def _rule(
    rule_id: str,
    title: str,
    severity: Severity,
    description: str,
    check: Callable[[Source], Outcome],
    recommendation: str | None = None,
) -> Rule:
    advice = recommendation or (
        "Review the model declaration and the live table together before changing either: a migration, a naming "
        "convention or another datasource can explain the difference."
    )
    return Rule(RuleDefinition(rule_id, title, ORM, severity, description, advice, _URL), check)


_URL = "https://docs.sqlalchemy.org/en/20/orm/declarative_tables.html"

RULES = (
    _rule("DB-HIB-002", "Declared entity relation name not found in the observed schema", "MEDIUM",
          "Reviews a mapped table name not observed in a complete table inventory of the default schema. Not proof "
          "the table is missing: a view, another schema or another datasource can hold it.", _missing_table),
    _rule("DB-HIB-003", "Declared column nullability differs from observed metadata", "MEDIUM",
          "Compares a column declared nullable=False with a database column that allows NULL. Primary-key columns "
          "are not compared.", lambda s: _per_column(s, _nullability)),
    _rule("DB-HIB-004", "Declared column length exceeds observed column size", "MEDIUM",
          "Compares a declared positive String length with a bounded CHAR/VARCHAR column. Unbounded text types are "
          "not compared.", lambda s: _per_column(s, _length)),
    _rule("DB-HIB-005", "Declared uniqueness has no observed enforcing key", "HIGH",
          "Reviews a declared unique column, UniqueConstraint or unique Index against the observed primary key and "
          "unique indexes; a unique key on a subset of the declared columns enforces it.", _missing_unique),
    _rule("DB-HIB-006", "Declared column name not found in the observed relation", "MEDIUM",
          "Reviews a declared column not observed in a found table whose column inventory is complete.",
          _missing_column),
    _rule("DB-HIB-007", "Declared association has no matching observed foreign key", "MEDIUM",
          "Reviews a declared ForeignKey/ForeignKeyConstraint against the observed child-to-parent column pairs. "
          "Observed definitions with unknown enforcement remain unknown; historical row validation is not inferred. "
          "A relationship() without a ForeignKey is not compared.", _missing_foreign_key),
    _rule("DB-HIB-009", "IDENTITY identifier column without database-side generation", "MEDIUM",
          "Reviews a column declared with Identity() or autoincrement=True that the PostgreSQL, MySQL or MariaDB "
          "inspector reports as not database-generated.", _generated_identity),
    _rule("DB-HIB-010", "Declared numeric precision or scale exceeds the observed column", "MEDIUM",
          "Compares a declared Numeric(precision, scale) with a bounded NUMERIC/DECIMAL column: a narrower scale "
          "rounds, fewer integer digits reject. Unconstrained columns are not compared.",
          lambda s: _per_column(s, _precision)),
    _rule("DB-HIB-011", "Declared table index has no matching observed index", "MEDIUM",
          "Cross-references explicit Table.indexes and Column(index=True) declarations against observed base-table "
          "indexes leading on the declared column list and direction.",
          _missing_declared_index,
          "Confirm the effective physical column names and add the missing index in a schema migration, or remove the "
          "stale Index declaration from the model mapping."),
    _rule("DB-HIB-012", "Non-nullable association join column allows NULL in the observed schema", "MEDIUM",
          "Compares non-nullable owning to-one relationship() join columns (nullable=False or innerjoin=True) on "
          "non-inheritance base tables with observed physical column nullability. Inheritance hierarchies are "
          "excluded.",
          _join_column_nullability,
          "Align the association mapping and physical schema: either add a NOT NULL constraint to the join column "
          "after verifying that no NULL rows exist, or relax nullable=False / innerjoin=True so the ORM does not "
          "assume an INNER JOIN is safe."),
    _rule("DB-HIB-013", "Enum constant name exceeds observed character column length", "HIGH",
          "Compares the longest stored string value of a sqlalchemy.Enum column (member names by default, or the "
          "values already computed by values_callable) against bounded physical VARCHAR/CHAR column lengths. "
          "TypeDecorator converters, native ENUM/SET columns and unbounded text columns are excluded.",
          _enum_value_length,
          "Widen the physical character column so every enum value representation fits, or shorten/convert the enum "
          "representation. Persisting an enum value longer than the column fails or truncates at runtime."),
    _rule("DB-HIB-014", "Declared sequence name not found in the observed schema", "HIGH",
          "Cross-references explicit Sequence declarations on mapped columns targeting the connected schema against "
          "a complete observed PostgreSQL sequence inventory.",
          _missing_sequence,
          "Verify the effective physical naming strategy and schema, then create the missing sequence in a migration "
          "or align the Sequence declaration with the existing sequence."),
    _rule("DB-SQLA-001", "Joined eager loading of a collection should stay bounded", "MEDIUM",
          'Detects SQLAlchemy relationship() collections mapped with lazy="joined" (or lazy=False). Default queries '
          "of the parent join the collection and can load all of its members, multiplying result rows. This is a "
          "mapping-risk prompt, not a measured query count.",
          _joined_collections,
          'Prefer lazy="selectin" or "select" for collections and load members with selectinload() where the use '
          'case needs them; keep joined loading for many-to-one.'),
)  # fmt: skip
