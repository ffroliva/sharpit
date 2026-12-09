"""MySQL/MariaDB index-detail completeness and comparison (port of BootUI 2.6.0).

Ports ``MySqlCatalogReader``, ``VendorSchemaMerge`` and ``IndexModel`` key-fact completeness and shape matching.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, cast

from sharpit.engine.collectors.database_advisor.catalog import Hit, Outcome, Source, Table, identity, pairs, where

_Obj = dict[str, Any]
_Columns = list[str | None]
_MARIADB_IGNORED_VISIBLE = {"YES": False, "NO": True}
_MYSQL_IS_VISIBLE = {"YES": True, "NO": False}
_COLLATION_ASCENDING = {"A": True, "D": False}
_GENERATED_EXTRA = ("STORED GENERATED", "VIRTUAL GENERATED", "PERSISTENT GENERATED")
_ORDINARY_METHODS = frozenset({"btree", "b-tree", "normal", "clustered"})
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
_NO_DUP_CANDIDATES = "No comparable index pairs were observed."
_NO_PK_CANDIDATES = "No comparable primary-key overlap candidates were observed."


@dataclass(frozen=True)
class _StatRow:
    """One ``information_schema.STATISTICS`` row parsed once with ``None`` for unknown facts."""

    table: str
    index: str
    position: int
    column: str | None
    sub_part: int | None
    collation: str | None
    index_type: str | None
    unique: bool
    visible: bool | None
    expression: str | None
    generated: bool | None
    definition_complete: bool


@dataclass(frozen=True)
class _KeyPart:
    column: str | None
    expression: str | None
    ascending: bool | None
    prefix_length: int | None

    @property
    def is_expression(self) -> bool:
        return self.column is None

    @property
    def is_prefix(self) -> bool:
        return self.prefix_length is not None and self.prefix_length > 0


@dataclass(frozen=True)
class _EnrichedIndex:
    name: str
    key_parts: tuple[_KeyPart, ...]
    unique: bool
    method: str | None
    partial: bool
    visible: bool | None
    valid: bool
    specialized: bool
    comparison_complete: bool
    uniqueness_known: bool
    options: tuple[tuple[str, str], ...]


def _norm_upper(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped.upper() if stripped else None


def _norm_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _mysql_visibility(row: dict[str, Any], dialect: str) -> bool | None:
    raw = row.get("ignored" if dialect == "mariadb" else "is_visible")
    text = str(raw).strip().upper() if raw is not None else ""
    if dialect == "mariadb":
        return _MARIADB_IGNORED_VISIBLE.get(text)
    return _MYSQL_IS_VISIBLE.get(text)


def _parse_sub_part(row: dict[str, Any]) -> tuple[int | None, bool]:
    if "sub_part" not in row:
        return None, False
    raw = row["sub_part"]
    if raw is None:
        return None, True
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None, False
    return raw, True


def _parse_generated(row: dict[str, Any]) -> bool | None:
    if "column_extra" not in row or row["column_extra"] is None:
        return None
    extra = str(row["column_extra"]).upper()
    return any(tag in extra for tag in _GENERATED_EXTRA)


def _column_text(raw: object) -> str | None:
    if isinstance(raw, str) or raw is None:
        return raw
    return str(raw)


def _parse_stat_row(raw: dict[str, Any], dialect: str) -> _StatRow | None:
    row = {str(k).lower(): v for k, v in raw.items()}
    tbl = row.get("table_name") if "table_name" in row else row.get("tbl")
    idx = row.get("index_name") if "index_name" in row else row.get("idx")
    if tbl is None or idx is None:
        return None
    seq = row.get("seq_in_index")
    position = seq if not isinstance(seq, bool) and isinstance(seq, int) and seq > 0 else 0
    known_pos = position > 0
    has_col = "column_name" in row or "col" in row
    col_raw = row.get("column_name") if "column_name" in row else row.get("col")
    column = _column_text(col_raw)
    sub_part, valid_sub_part = _parse_sub_part(row)
    non_unique = row.get("non_unique")
    known_uniq = not isinstance(non_unique, bool) and isinstance(non_unique, int) and non_unique in (0, 1)
    has_expr = "expression" in row
    return _StatRow(
        table=str(tbl),
        index=str(idx),
        position=position,
        column=column,
        sub_part=sub_part,
        collation=_norm_upper(row.get("collation")),
        index_type=_norm_upper(row.get("index_type")),
        unique=known_uniq and non_unique == 0,
        visible=_mysql_visibility(row, dialect),
        expression=_norm_text(row.get("expression")),
        generated=_parse_generated(row),
        definition_complete=known_pos and known_uniq and has_col and valid_sub_part and has_expr,
    )


def _consistent_index_rows(
    raw_rows: list[dict[str, Any]], dialect: str, truncated: bool
) -> dict[tuple[str, str], tuple[_StatRow, ...]]:
    """Group STATISTICS rows and mark incomplete groups, including only the final truncated tail."""
    groups: dict[tuple[str, str], list[_StatRow]] = {}
    for raw in raw_rows:
        parsed = _parse_stat_row(raw, dialect)
        if parsed is not None:
            groups.setdefault((parsed.table, parsed.index), []).append(parsed)
    consistent: dict[tuple[str, str], tuple[_StatRow, ...]] = {}
    total = len(groups)
    for group_no, (key, group) in enumerate(groups.items(), start=1):
        first = group[0]
        complete = not (truncated and group_no == total)
        for expected, row in enumerate(group, start=1):
            complete &= (
                row.definition_complete
                and row.position == expected
                and row.unique == first.unique
                and row.visible == first.visible
                and row.index_type == first.index_type
            )
        consistent[key] = tuple(replace(row, definition_complete=complete) for row in group)
    return consistent


def _mysql_engines(source: Source) -> dict[str, str] | None:
    vendor = cast(_Obj, source.catalog.get("vendor") or {})
    engines = vendor.get("engines")
    if not isinstance(engines, dict):
        return None
    engines_dict = cast(_Obj, engines)
    if "error" in engines_dict or engines_dict.get("truncated"):
        return None
    found: dict[str, str] = {}
    for raw in cast("list[dict[str, Any]]", engines_dict.get("rows") or []):
        row = {str(k).lower(): v for k, v in raw.items()}
        tbl = row.get("tbl") if "tbl" in row else row.get("table_name")
        if tbl is not None:
            found[str(tbl)] = str(row.get("engine") or "").upper()
    return found


def _mysql_index_details(source: Source) -> dict[tuple[str, str], tuple[_StatRow, ...]] | str:
    vendor = cast(_Obj, source.catalog.get("vendor") or {})
    found = vendor.get("indexDetails")
    if not isinstance(found, dict):
        return "The indexDetails catalog was not read for this scan."
    found_dict = cast(_Obj, found)
    if "error" in found_dict:
        return f"The indexDetails catalog read failed: {found_dict['error']}"
    raw_rows = cast("list[dict[str, Any]]", found_dict.get("rows") or [])
    return _consistent_index_rows(raw_rows, source.dialect, bool(found_dict.get("truncated")))


def _available_details(
    source: Source,
    has_candidates: Callable[[Table], bool],
    empty_message: str,
) -> dict[tuple[str, str], tuple[_StatRow, ...]] | str:
    details = _mysql_index_details(source)
    if isinstance(details, str):
        return details if any(has_candidates(t) for t in source.tables) else empty_message
    return details


def _non_temporal_ruled_out(table: Table, columns: list[str | None]) -> bool:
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


def _unenriched_index(ix: dict[str, Any]) -> _EnrichedIndex:
    options = cast("dict[str, str]", ix.get("options") or {})
    unique_raw = ix.get("unique")
    parts = tuple(_KeyPart(col, None, None, None) for col in cast(_Columns, ix["columns"]))
    return _EnrichedIndex(
        name=str(ix["name"]),
        key_parts=parts,
        unique=bool(unique_raw),
        method=None,
        partial=options.get("postgresql_where", "None") != "None",
        visible=None,
        valid=True,
        specialized=False,
        comparison_complete=False,
        uniqueness_known=isinstance(unique_raw, bool),
        options=tuple(sorted(options.items())),
    )


def _jdbc_direction_agrees(sorting: dict[object, object], column: str, ascending: bool | None) -> bool:
    if column not in sorting:
        return True
    sort_text = str(sorting[column]).lower()
    if "desc" in sort_text:
        return ascending is False
    if "asc" in sort_text:
        return ascending is True
    return True


def _build_key_parts(ix: dict[str, Any], ordered: list[_StatRow]) -> tuple[tuple[_KeyPart, ...], bool]:
    sorting = cast("dict[object, object]", ix.get("column_sorting") or {})
    jdbc_cols = cast(_Columns, ix["columns"])
    parts: list[_KeyPart] = []
    jdbc_agrees = True
    for detail, jdbc_col in zip(ordered, jdbc_cols, strict=True):
        if detail.column is None or not detail.column.strip() or detail.expression is not None:
            parts.append(_KeyPart(None, detail.expression, None, None))
            jdbc_agrees = False
            continue
        ascending = _COLLATION_ASCENDING.get(detail.collation) if detail.collation is not None else None
        parts.append(_KeyPart(detail.column, None, ascending, detail.sub_part))
        jdbc_agrees &= jdbc_col == detail.column and _jdbc_direction_agrees(sorting, detail.column, ascending)
    return tuple(parts), jdbc_agrees


def _ordinary_row_complete(detail: _StatRow) -> bool:
    return (
        detail.column is not None
        and bool(detail.column.strip())
        and detail.expression is None
        and detail.generated is False
        and detail.sub_part is None
        and detail.collation in ("A", "D")
    )


def _enrich_index(
    table: Table,
    ix: dict[str, Any],
    dialect: str,
    innodb: bool,
    rows: tuple[_StatRow, ...] | None,
) -> _EnrichedIndex:
    columns = cast(_Columns, ix["columns"])
    if not rows or len(rows) != len(columns):
        return _unenriched_index(ix)
    ordered = sorted(rows, key=lambda r: r.position)
    if [r.position for r in ordered] != list(range(1, len(ordered) + 1)):
        return _unenriched_index(ix)
    key_parts, jdbc_agrees = _build_key_parts(ix, ordered)
    first = ordered[0]
    visible = first.visible if all(d.visible == first.visible for d in ordered) else None
    consistent_method = all(d.index_type == first.index_type for d in ordered)
    jdbc_unique = ix.get("unique")
    uniqueness_known = (
        all(d.definition_complete for d in ordered)
        and all(d.unique == first.unique for d in ordered)
        and (not isinstance(jdbc_unique, bool) or jdbc_unique == first.unique)
    )
    maria_ok = dialect != "mariadb" or not first.unique or _non_temporal_ruled_out(table, [p.column for p in key_parts])
    comparison_complete = (
        uniqueness_known
        and innodb
        and jdbc_agrees
        and consistent_method
        and first.index_type == "BTREE"
        and visible is not None
        and maria_ok
        and all(_ordinary_row_complete(d) for d in ordered)
    )
    method = first.index_type.lower() if consistent_method and first.index_type is not None else None
    options = cast("dict[str, str]", ix.get("options") or {})
    return _EnrichedIndex(
        name=str(ix["name"]),
        key_parts=key_parts,
        unique=first.unique if uniqueness_known else bool(jdbc_unique),
        method=method,
        partial=options.get("postgresql_where", "None") != "None",
        visible=visible,
        valid=True,
        specialized=any(d.generated is True for d in ordered),
        comparison_complete=comparison_complete,
        uniqueness_known=uniqueness_known,
        options=tuple(sorted(options.items())),
    )


def _ordinary_comparison_candidate(ix: _EnrichedIndex) -> bool:
    return (
        not ix.partial
        and not ix.specialized
        and ix.valid
        and not any(part.is_expression or part.is_prefix for part in ix.key_parts)
    )


def _method_known_unsupported(ix: _EnrichedIndex) -> bool:
    return bool(ix.method) and ix.method not in _ORDINARY_METHODS


def _is_comparable(ix: _EnrichedIndex) -> bool:
    return (
        ix.comparison_complete
        and ix.uniqueness_known
        and bool(ix.method)
        and not _method_known_unsupported(ix)
        and ix.visible is not None
        and ix.valid
        and _ordinary_comparison_candidate(ix)
        and bool(ix.key_parts)
        and all(part.ascending is not None for part in ix.key_parts)
    )


def _comparable_method_with(left: _EnrichedIndex, right: _EnrichedIndex) -> bool:
    if not left.method or not right.method:
        return True
    return left.method == right.method or (left.method in _ORDINARY_METHODS and right.method in _ORDINARY_METHODS)


def _sorted_key_columns(ix: _EnrichedIndex) -> list[str]:
    return sorted("" if part.is_expression else (part.column or "") for part in ix.key_parts)


def _shares_comparison_shape(left: _EnrichedIndex, right: _EnrichedIndex) -> bool:
    return _comparable_method_with(left, right) and _sorted_key_columns(left) == _sorted_key_columns(right)


def _exact_key(ix: _EnrichedIndex) -> tuple[Any, ...]:
    return (ix.key_parts, ix.unique, ix.method, ix.visible, ix.options)


def _has_dup_candidates(table: Table) -> bool:
    pk_names = {"PRIMARY", table.get("primaryKeyName")}
    return sum(1 for ix in table["indexes"] if ix["name"] not in pk_names) >= 2


def _has_unmodelled_duplicate_risk(possible: list[_EnrichedIndex]) -> bool:
    for i, ix in enumerate(possible):
        if _is_comparable(ix):
            continue
        if any(i != j and _shares_comparison_shape(ix, other) for j, other in enumerate(possible)):
            return True
    return False


def duplicate_index_mysql(source: Source) -> Outcome:
    """DB-SCHEMA-003 on MySQL/MariaDB using BootUI 2.6.0 completeness and shape rules."""
    engines = _mysql_engines(source)
    details = _available_details(source, _has_dup_candidates, _NO_DUP_CANDIDATES)
    if isinstance(details, str):
        return details
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for table in source.tables:
        innodb = engines is not None and engines.get(table["name"]) == "INNODB"
        pk_names = {"PRIMARY", table.get("primaryKeyName")}
        enriched = [
            _enrich_index(table, ix, source.dialect, innodb, details.get((table["name"], ix["name"])))
            for ix in table["indexes"]
            if ix["name"] not in pk_names
        ]
        possible = [ix for ix in enriched if _ordinary_comparison_candidate(ix)]
        comparable = [ix for ix in possible if _is_comparable(ix)]
        eligible += len(comparable) * (len(comparable) - 1) // 2
        if _has_unmodelled_duplicate_risk(possible):
            unknown = unknown or f"{table['name']}: index comparison semantics are incomplete or unsupported."
        groups: dict[Any, list[str]] = {}
        for ix in comparable:
            groups.setdefault(_exact_key(ix), []).append(ix.name)
        hits += pairs(source, table, groups, "indexes", "index")
    if hits:
        return hits
    if unknown is not None:
        return unknown
    return _NO_DUP_CANDIDATES if eligible == 0 else []


def _could_duplicate_primary_key(table: Table, backing: _EnrichedIndex | None, index: _EnrichedIndex) -> bool:
    pk_cols = cast("list[str]", table["primaryKey"])
    backing_cols: list[str | None] = list(pk_cols) if backing is None else [part.column for part in backing.key_parts]
    if (
        len(backing_cols) < len(pk_cols)
        or any(col is None or not col.strip() for col in backing_cols)
        or not index.key_parts
        or any(part.column is None or not part.column.strip() for part in index.key_parts)
    ):
        return True
    index_cols = [part.column for part in index.key_parts]
    return len(index_cols) <= len(backing_cols) and index_cols == backing_cols[: len(index_cols)]


def _raw_could_duplicate_pk(table: Table, ix: dict[str, Any]) -> bool:
    pk_cols = cast("list[str]", table["primaryKey"])
    cols = cast(_Columns, ix["columns"])
    if not cols or any(col is None or not col.strip() for col in cols):
        return True
    return len(cols) <= len(pk_cols) and cols == pk_cols[: len(cols)]


def _has_pk_candidates(table: Table) -> bool:
    if table["truncated"] or not table["primaryKey"]:
        return False
    pk_names = {"PRIMARY", table.get("primaryKeyName")}
    return any(
        ix["name"] not in pk_names
        and (bool(ix.get("unique")) or not isinstance(ix.get("unique"), bool))
        and _raw_could_duplicate_pk(table, ix)
        for ix in table["indexes"]
    )


def _pk_backing_index(
    table: Table,
    dialect: str,
    innodb: bool,
    details: dict[tuple[str, str], tuple[_StatRow, ...]],
) -> _EnrichedIndex | None:
    pk_name = table.get("primaryKeyName") or "PRIMARY"
    pk_rows = details.get((table["name"], pk_name)) or details.get((table["name"], "PRIMARY"))
    if not pk_rows:
        return None
    default_pk: dict[str, Any] = {"name": pk_name, "columns": table["primaryKey"], "unique": True, "options": {}}
    pk_ix = next(
        (cast(_Obj, ix) for ix in table["indexes"] if ix["name"] in (pk_name, "PRIMARY")),
        default_pk,
    )
    return _enrich_index(table, pk_ix, dialect, innodb, pk_rows)


def _pk_overlap_candidates(
    source: Source,
    table: Table,
    innodb: bool,
    details: dict[tuple[str, str], tuple[_StatRow, ...]],
    backing: _EnrichedIndex | None,
) -> list[_EnrichedIndex]:
    pk_names = {"PRIMARY", table.get("primaryKeyName")}
    candidates: list[_EnrichedIndex] = []
    for raw_ix in table["indexes"]:
        if raw_ix["name"] in pk_names:
            continue
        ix = _enrich_index(table, raw_ix, source.dialect, innodb, details.get((table["name"], raw_ix["name"])))
        if (
            (ix.unique or not ix.uniqueness_known)
            and _ordinary_comparison_candidate(ix)
            and not _method_known_unsupported(ix)
            and _could_duplicate_primary_key(table, backing, ix)
        ):
            candidates.append(ix)
    return candidates


def _pk_overlap_table(
    source: Source,
    table: Table,
    innodb: bool,
    details: dict[tuple[str, str], tuple[_StatRow, ...]],
) -> tuple[list[Hit], int, str | None]:
    if table["truncated"] or not table["primaryKey"]:
        return [], 0, None
    backing = _pk_backing_index(table, source.dialect, innodb, details)
    candidates = _pk_overlap_candidates(source, table, innodb, details, backing)
    if not candidates:
        return [], 0, None
    if backing is None or not _is_comparable(backing):
        return [], 0, f"{table['name']}: primary-key backing identity or full index semantics are unknown."
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for ix in candidates:
        if not _is_comparable(ix):
            unknown = unknown or f"{table['name']} unique index {ix.name} has unknown comparison semantics."
            continue
        eligible += 1
        if _exact_key(ix) == _exact_key(backing):
            hits.append(
                (
                    where(source, table, f".{ix.name}"),
                    f"Datasource `{source.name}`: unique index `{ix.name}` on `{table['name']}` has the same "
                    f"observed definition as primary-key backing index `{backing.name}`.",
                    identity(source, table, f"index={ix.name}"),
                )
            )
    return hits, eligible, unknown


def pk_overlap_mysql(source: Source) -> Outcome:
    """DB-SCHEMA-005 on MySQL/MariaDB using BootUI 2.6.0 ``couldDuplicatePrimaryKey``."""
    engines = _mysql_engines(source)
    details = _available_details(source, _has_pk_candidates, _NO_PK_CANDIDATES)
    if isinstance(details, str):
        return details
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
    return _NO_PK_CANDIDATES if eligible == 0 else []
