"""Vendor rules (port of BootUI 2.2.0): DB-PG-001..005 and DB-SERVER-001/002 on PostgreSQL, DB-MYSQL-001..003 and
DB-SCHEMA-010 on MySQL/MariaDB. ``DB-ORACLE-*`` is dropped (no verified read-only path, spec §5.0).

``read_vendor(conn, bounds)`` runs fixed catalog statements (no parameters, no ``%``) inside the advisor's read-only
read: on PostgreSQL each in a savepoint, so a denied view does not abort the transaction. Each fact is its rows (at
most ``bounds.vendor_rows``) or the error's first line. A rule on another dialect, a fact not read or a failed read is
``SKIPPED`` with the reason, never a pass.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, cast

from sharpit.engine.advisors.rules import RuleDefinition, Severity
from sharpit.engine.collectors.database_advisor.catalog import (
    Hit,
    NotApplicable,
    Outcome,
    PartialHits,
    Rule,
    Source,
    unreadable,
)
from sharpit.engine.masking import Masker
from sharpit.engine.sqla.inspect import CatalogBounds, error_text
from sharpit.engine.sqltext import Dialect, dialect_of_name

PG = ("postgresql",)
MYSQL = ("mysql", "mariadb")
THRESHOLD = 0.8
NOT_READ = "The vendor catalog was not read for this scan."
_NO_CHECK_CONSTRAINTS = NotApplicable("Not applicable: check constraints require MySQL 8.0.16 or later.")
NONTRANSACTIONAL = frozenset({"MYISAM", "MRG_MYISAM", "MERGE", "MEMORY", "HEAP", "ARCHIVE", "CSV", "ARIA"})
_INT_MAX = {"tinyint": 127, "smallint": 32767, "mediumint": 8388607, "int": 2147483647, "integer": 2147483647,
            "bigint": 9223372036854775807}  # fmt: skip

_PG_SQL = {
    "invalidIndexes": "SELECT t.relname AS tbl, c.relname AS idx FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid "
    "JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = current_schema() AND t.relkind <> 'p' "
    "AND NOT (i.indisvalid AND i.indisready AND i.indislive) "
    "AND NOT EXISTS (SELECT 1 FROM pg_stat_progress_create_index p WHERE p.index_relid = i.indexrelid) ORDER BY 1, 2",
    "currentSchema": "SELECT current_schema() AS schema",
    "sequences": "SELECT schemaname AS schema, sequencename AS seq, last_value, min_value, max_value, increment_by "
    "FROM pg_sequences WHERE schemaname = current_schema() ORDER BY 1, 2",
    "replicaIdentity": "SELECT DISTINCT c.relname AS tbl, c.relreplident::text AS identity, "
    "EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid AND i.indisprimary) AS has_pk, "
    "EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid AND i.indisreplident AND i.indisvalid) AS has_index "
    "FROM pg_publication p JOIN pg_publication_tables pt ON pt.pubname = p.pubname "
    "JOIN pg_namespace n ON n.nspname = pt.schemaname "
    "JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = pt.tablename "
    "WHERE (p.pubupdate OR p.pubdelete) AND pt.schemaname = current_schema() ORDER BY 1",
    "unlogged": "SELECT c.relname AS tbl FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND c.relkind = 'r' AND c.relpersistence = 'u' AND NOT EXISTS "
    "(SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e') "
    "ORDER BY 1",
    "emptyPartitioned": "SELECT c.relname AS tbl FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND c.relkind = 'p' "
    "AND NOT EXISTS (SELECT 1 FROM pg_inherits inh WHERE inh.inhparent = c.oid) "
    "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid "
    "AND d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e') ORDER BY 1",
    # Read the server value, not the transaction-local timeout on the advisor's read.
    "settings": "SELECT name, reset_val AS setting FROM pg_settings "
    "WHERE name IN ('idle_in_transaction_session_timeout', 'transaction_timeout')",
}
_PG_NOT_VALID_SQL = (
    "SELECT t.relname AS tbl, con.conname AS name, con.contype AS type, "
    "pg_get_constraintdef(con.oid) AS definition, {} AS is_enforced FROM pg_constraint con "
    "JOIN pg_class t ON t.oid = con.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
    "WHERE n.nspname = current_schema() AND NOT con.convalidated AND con.contype IN ('f', 'c', 'n') "
    "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_constraint'::regclass "
    "AND d.objid = con.oid AND d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e') ORDER BY 1, 2"
)
_PG_NOT_VALID_18_SQL = _PG_NOT_VALID_SQL.format("con.conenforced")
_PG_NOT_VALID_PRE18_SQL = _PG_NOT_VALID_SQL.format("true")
_PG_NOT_VALID_UNKNOWN_SQL = _PG_NOT_VALID_SQL.format("NULL::boolean")
_PG_FK_DETAILS_SQL = (
    "SELECT t.relname AS table_name, c.conname AS constraint_name, "
    "c.convalidated AS is_validated, {} AS declared_enforced, "
    "(t.relkind = 'r' AND referenced.relkind = 'r' "
    "AND NOT EXISTS (SELECT 1 FROM pg_inherits inh "
    "WHERE inh.inhrelid IN (c.conrelid, c.confrelid) OR inh.inhparent IN (c.conrelid, c.confrelid))) "
    "AS ordinary_relations, "
    "count(g.oid) AS trigger_count, "
    "count(g.oid) FILTER (WHERE g.tgrelid = c.conrelid AND g.tgconstrrelid = c.confrelid "
    "AND g.tgtype = 5 AND g.tgfoid = 'pg_catalog.\"RI_FKey_check_ins\"()'::regprocedure) AS child_insert_count, "
    "count(g.oid) FILTER (WHERE g.tgrelid = c.conrelid AND g.tgconstrrelid = c.confrelid "
    "AND g.tgtype = 17 AND g.tgfoid = 'pg_catalog.\"RI_FKey_check_upd\"()'::regprocedure) AS child_update_count, "
    "count(g.oid) FILTER (WHERE g.tgrelid = c.confrelid AND g.tgconstrrelid = c.conrelid "
    "AND g.tgtype = 9 AND g.tgfoid = CASE c.confdeltype "
    "WHEN 'a' THEN 'pg_catalog.\"RI_FKey_noaction_del\"()'::regprocedure "
    "WHEN 'r' THEN 'pg_catalog.\"RI_FKey_restrict_del\"()'::regprocedure "
    "WHEN 'c' THEN 'pg_catalog.\"RI_FKey_cascade_del\"()'::regprocedure "
    "WHEN 'n' THEN 'pg_catalog.\"RI_FKey_setnull_del\"()'::regprocedure "
    "WHEN 'd' THEN 'pg_catalog.\"RI_FKey_setdefault_del\"()'::regprocedure END) AS parent_delete_count, "
    "count(g.oid) FILTER (WHERE g.tgrelid = c.confrelid AND g.tgconstrrelid = c.conrelid "
    "AND g.tgtype = 17 AND g.tgfoid = CASE c.confupdtype "
    "WHEN 'a' THEN 'pg_catalog.\"RI_FKey_noaction_upd\"()'::regprocedure "
    "WHEN 'r' THEN 'pg_catalog.\"RI_FKey_restrict_upd\"()'::regprocedure "
    "WHEN 'c' THEN 'pg_catalog.\"RI_FKey_cascade_upd\"()'::regprocedure "
    "WHEN 'n' THEN 'pg_catalog.\"RI_FKey_setnull_upd\"()'::regprocedure "
    "WHEN 'd' THEN 'pg_catalog.\"RI_FKey_setdefault_upd\"()'::regprocedure END) AS parent_update_count, "
    "bool_and(g.tgisinternal AND g.tgqual IS NULL AND g.tgnargs = 0 "
    "AND g.tgattr::text = '') AS native_trigger_shape, "
    "bool_and(g.tgenabled IN ('O', 'D', 'R', 'A')) AS trigger_modes_known, "
    "bool_and(CASE current_setting('session_replication_role') "
    "WHEN 'origin' THEN g.tgenabled IN ('O', 'A') "
    "WHEN 'local' THEN g.tgenabled IN ('O', 'A') "
    "WHEN 'replica' THEN g.tgenabled IN ('R', 'A') "
    "ELSE NULL::boolean END) AS triggers_enabled, "
    "bool_and(CASE current_setting('session_replication_role') "
    "WHEN 'origin' THEN g.tgenabled IN ('O', 'A') "
    "WHEN 'local' THEN g.tgenabled IN ('O', 'A') "
    "WHEN 'replica' THEN g.tgenabled IN ('R', 'A') "
    "ELSE NULL::boolean END) FILTER (WHERE g.tgrelid = c.confrelid AND g.tgconstrrelid = c.conrelid "
    "AND g.tgtype = 9 AND g.tgfoid = CASE c.confdeltype "
    "WHEN 'a' THEN 'pg_catalog.\"RI_FKey_noaction_del\"()'::regprocedure "
    "WHEN 'r' THEN 'pg_catalog.\"RI_FKey_restrict_del\"()'::regprocedure "
    "WHEN 'c' THEN 'pg_catalog.\"RI_FKey_cascade_del\"()'::regprocedure "
    "WHEN 'n' THEN 'pg_catalog.\"RI_FKey_setnull_del\"()'::regprocedure "
    "WHEN 'd' THEN 'pg_catalog.\"RI_FKey_setdefault_del\"()'::regprocedure END) AS parent_delete_enabled, "
    "bool_and(CASE current_setting('session_replication_role') "
    "WHEN 'origin' THEN g.tgenabled IN ('O', 'A') "
    "WHEN 'local' THEN g.tgenabled IN ('O', 'A') "
    "WHEN 'replica' THEN g.tgenabled IN ('R', 'A') "
    "ELSE NULL::boolean END) FILTER (WHERE g.tgrelid = c.confrelid AND g.tgconstrrelid = c.conrelid "
    "AND g.tgtype = 17 AND g.tgfoid = CASE c.confupdtype "
    "WHEN 'a' THEN 'pg_catalog.\"RI_FKey_noaction_upd\"()'::regprocedure "
    "WHEN 'r' THEN 'pg_catalog.\"RI_FKey_restrict_upd\"()'::regprocedure "
    "WHEN 'c' THEN 'pg_catalog.\"RI_FKey_cascade_upd\"()'::regprocedure "
    "WHEN 'n' THEN 'pg_catalog.\"RI_FKey_setnull_upd\"()'::regprocedure "
    "WHEN 'd' THEN 'pg_catalog.\"RI_FKey_setdefault_upd\"()'::regprocedure END) AS parent_update_enabled "
    "FROM pg_constraint c "
    "JOIN pg_class t ON t.oid = c.conrelid "
    "JOIN pg_namespace n ON n.oid = t.relnamespace "
    "JOIN pg_class referenced ON referenced.oid = c.confrelid "
    "LEFT JOIN pg_trigger g ON g.tgconstraint = c.oid "
    "WHERE c.contype = 'f' AND n.nspname = current_schema() "
    "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_constraint'::regclass "
    "AND d.objid = c.oid AND d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e') "
    "GROUP BY t.relname, c.oid, c.conname, c.convalidated, c.conrelid, c.confrelid, t.relkind, referenced.relkind "
    "ORDER BY 1, 2"
)
_PG_FK_DETAILS_18_SQL = _PG_FK_DETAILS_SQL.format("bool_and(c.conenforced)")
_PG_FK_DETAILS_PRE18_SQL = _PG_FK_DETAILS_SQL.format("true")
_PG_FK_DETAILS_UNKNOWN_SQL = _PG_FK_DETAILS_SQL.format("NULL::boolean")
_MYSQL_SQL = {
    "engines": "SELECT TABLE_NAME AS tbl, ENGINE AS engine FROM information_schema.TABLES "
    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE' ORDER BY 1",
    "utf8mb3": "SELECT TABLE_NAME AS tbl, NULL AS col FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
    "AND TABLE_TYPE = 'BASE TABLE' AND SUBSTRING_INDEX(TABLE_COLLATION, '_', 1) IN ('utf8', 'utf8mb3') "
    "UNION ALL SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
    "AND CHARACTER_SET_NAME IN ('utf8', 'utf8mb3') ORDER BY 1, 2",
    "autoIncrement": "SELECT t.TABLE_NAME AS tbl, c.COLUMN_NAME AS col, c.COLUMN_TYPE AS column_type, "
    "t.AUTO_INCREMENT AS next_value FROM information_schema.TABLES t JOIN information_schema.COLUMNS c "
    "ON c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME WHERE t.TABLE_SCHEMA = DATABASE() "
    "AND t.AUTO_INCREMENT IS NOT NULL AND LOCATE('auto_increment', c.EXTRA) > 0 ORDER BY 1",
}
_INVISIBLE_SQL = "SELECT DISTINCT TABLE_NAME AS tbl, INDEX_NAME AS idx FROM information_schema.STATISTICS " \
    "WHERE TABLE_SCHEMA = DATABASE() AND {} ORDER BY 1, 2"  # fmt: skip
_INDEX_DETAILS_SQL = (
    "SELECT s.TABLE_NAME AS TABLE_NAME, s.INDEX_NAME AS INDEX_NAME, s.SEQ_IN_INDEX AS SEQ_IN_INDEX, "
    "s.COLUMN_NAME AS COLUMN_NAME, s.SUB_PART AS SUB_PART, s.COLLATION AS COLLATION, "
    "s.INDEX_TYPE AS INDEX_TYPE, s.NON_UNIQUE AS NON_UNIQUE, {vis}, {expr}, c.EXTRA AS COLUMN_EXTRA "
    "FROM information_schema.STATISTICS s "
    "LEFT JOIN information_schema.COLUMNS c ON c.TABLE_SCHEMA = s.TABLE_SCHEMA "
    "AND c.TABLE_NAME = s.TABLE_NAME AND c.COLUMN_NAME = s.COLUMN_NAME "
    "WHERE s.TABLE_SCHEMA = DATABASE() ORDER BY s.TABLE_NAME, s.INDEX_NAME, s.SEQ_IN_INDEX"
)
_UNENFORCED_CHECKS_SQL = (
    "SELECT tc.TABLE_NAME AS tbl, tc.CONSTRAINT_NAME AS name FROM information_schema.TABLE_CONSTRAINTS tc "
    "JOIN information_schema.TABLES t ON t.TABLE_SCHEMA = tc.TABLE_SCHEMA AND t.TABLE_NAME = tc.TABLE_NAME "
    "WHERE tc.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = 'BASE TABLE' AND tc.CONSTRAINT_TYPE = 'CHECK' "
    "AND tc.ENFORCED = 'NO' ORDER BY 1, 2"
)


def _dialect_version(dialect: Any) -> tuple[int, ...] | None:
    raw = getattr(dialect, "server_version_info", None)
    if not isinstance(raw, tuple):
        return None
    parts: list[int] = []
    for item in cast("tuple[object, ...]", raw):
        if isinstance(item, bool) or not isinstance(item, int):
            break
        parts.append(item)
    return tuple(parts) if parts else None


def _dialect_at_least(dialect: Any, *minimum: int) -> bool:
    parts = _dialect_version(dialect)
    if parts is None:
        return True  # unknown version: attempt gated read so unsupported columns fail to SKIPPED
    padded = (*parts, *(0,) * len(minimum))[: len(minimum)]
    return padded >= minimum


def _pg_statements(dialect: Any) -> dict[str, str]:
    version = _dialect_version(dialect)
    if version is None:
        not_valid, fk_details = _PG_NOT_VALID_UNKNOWN_SQL, _PG_FK_DETAILS_UNKNOWN_SQL
    elif version >= (18,):
        not_valid, fk_details = _PG_NOT_VALID_18_SQL, _PG_FK_DETAILS_18_SQL
    else:
        not_valid, fk_details = _PG_NOT_VALID_PRE18_SQL, _PG_FK_DETAILS_PRE18_SQL
    return {**_PG_SQL, "notValid": not_valid, "fkDetails": fk_details}


def _visibility_column(dialect: Any, mariadb: bool) -> str:
    if mariadb:
        return "s.IGNORED AS IGNORED" if _dialect_at_least(dialect, 10, 6) else "NULL AS IGNORED"
    return "s.IS_VISIBLE AS IS_VISIBLE" if _dialect_at_least(dialect, 8, 0) else "NULL AS IS_VISIBLE"


def _statements(dialect: Any) -> dict[str, str]:
    name = str(getattr(dialect, "name", ""))
    if name in PG:
        return _pg_statements(dialect)
    if name not in MYSQL:
        return {}
    mariadb = name == "mariadb" or getattr(dialect, "is_mariadb", False) is True
    vis = _visibility_column(dialect, mariadb)
    expr = "NULL AS EXPRESSION" if mariadb or not _dialect_at_least(dialect, 8, 0, 13) else "s.EXPRESSION AS EXPRESSION"
    statements = {
        **_MYSQL_SQL,
        "invisible": _INVISIBLE_SQL.format("IGNORED = 'YES'" if mariadb else "IS_VISIBLE = 'NO'"),
        "indexDetails": _INDEX_DETAILS_SQL.format(vis=vis, expr=expr),
    }
    if not mariadb:
        statements["unenforcedChecks"] = _UNENFORCED_CHECKS_SQL
    return statements


def _opt_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _exact_int(value: Any, expected: int) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value == expected


def _fk_detail(row: dict[str, Any]) -> dict[str, Any]:
    declared = _opt_bool(row.get("declared_enforced"))
    enforced: bool | None = declared
    delete_enabled: bool | None = declared
    update_enabled: bool | None = declared
    if declared is not False:
        supported = (
            declared is True
            and _opt_bool(row.get("ordinary_relations")) is True
            and _exact_int(row.get("trigger_count"), 4)
            and _exact_int(row.get("child_insert_count"), 1)
            and _exact_int(row.get("child_update_count"), 1)
            and _exact_int(row.get("parent_delete_count"), 1)
            and _exact_int(row.get("parent_update_count"), 1)
            and _opt_bool(row.get("native_trigger_shape")) is True
            and _opt_bool(row.get("trigger_modes_known")) is True
        )
        enforced = _opt_bool(row.get("triggers_enabled")) if supported else None
        delete_enabled = _opt_bool(row.get("parent_delete_enabled")) if supported else None
        update_enabled = _opt_bool(row.get("parent_update_enabled")) if supported else None
    return {
        "schema": row.get("schema"),
        "table": row["table_name"],
        "constraint": row["constraint_name"],
        "enforced": enforced,
        "validated": _opt_bool(row.get("is_validated")),
        "deleteActionEnabled": delete_enabled,
        "updateActionEnabled": update_enabled,
    }


def _fetch(conn: Any, sql: str, limit: int) -> tuple[list[str], list[Any]]:
    result = conn.exec_driver_sql(sql)
    return list(result.keys()), result.fetchmany(limit + 1)


def read_vendor(conn: Any, bounds: CatalogBounds, masker: Masker) -> dict[str, Any]:
    """The vendor facts behind ``conn`` (run it inside the read-only read); ``{}`` on any other dialect."""
    facts: dict[str, Any] = {}
    savepoint = conn.dialect.name in PG  # a failed statement must not abort the read's transaction
    dialect = dialect_of_name(conn.dialect.name) or Dialect.UNSUPPORTED
    for name, sql in _statements(conn.dialect).items():
        try:
            if savepoint:
                with conn.begin_nested():
                    keys, rows = _fetch(conn, sql, bounds.vendor_rows)
            else:
                keys, rows = _fetch(conn, sql, bounds.vendor_rows)
        except Exception as exc:  # noqa: BLE001 - one denied view skips its rules; never the scan
            facts[name] = {"error": error_text(exc, masker, dialect)}
            continue
        raw_rows = [dict(zip(keys, row, strict=True)) for row in rows[: bounds.vendor_rows]]
        kept = [_fk_detail(row) for row in raw_rows] if name == "fkDetails" else raw_rows
        facts[name] = {"rows": kept, "truncated": len(rows) > bounds.vendor_rows}
    return facts


# --- the checks --------------------------------------------------------------------------------------------------


def _other_dialect(source: Source, dialects: tuple[str, ...]) -> NotApplicable:
    return NotApplicable(
        f"This check reads the {' or '.join(dialects)} catalog; datasource {source.name} is {source.dialect}."
    )


def _rows(source: Source, dialects: tuple[str, ...], fact: str) -> list[dict[str, Any]] | str:
    if source.dialect not in dialects:
        return _other_dialect(source, dialects)
    if (reason := unreadable(source)) is not None:
        return reason
    found = source.catalog.get("vendor", {}).get(fact)
    if found is None:
        return NOT_READ
    if "error" in found:
        return f"The {fact} catalog read failed: {found['error']}"
    if found.get("truncated"):
        return f"The {fact} catalog was truncated at the configured row bound."
    return found["rows"]


def _hit(source: Source, where: str, text: str, *parts: str) -> Hit:
    return f"{source.name}/{where}", f"Datasource `{source.name}`: {text}", "|".join((f"ds={source.name}", *parts))


def _listed(dialects: tuple[str, ...], fact: str, text: str) -> Callable[[Source], Outcome]:
    """A rule whose every row is one finding: ``text`` formats a row (``tbl``, ``idx``, ``name``)."""

    def check(source: Source) -> Outcome:
        rows = _rows(source, dialects, fact)
        if isinstance(rows, str):
            return rows
        hits: list[Hit] = []
        for row in rows:
            k = "idx" if "idx" in row else "name"
            where = row["tbl"] + (f".{row[k]}" if k in row else "")
            hits.append(_hit(source, where, text.format(**row), f"table={row['tbl']}", f"object={where}"))
        return hits

    return check


def _declaration_wording(enforced: Any) -> str:
    if enforced is True:
        return "Declaration is ENFORCED. "
    if enforced is False:
        return "Declaration is NOT ENFORCED. "
    return "Declaration enforcement state is unknown. "


def _unvalidated_constraints(source: Source) -> Outcome:
    rows = _rows(source, PG, "notValid")
    if isinstance(rows, str):
        return rows
    kinds = {"f": "foreign key", "n": "not-null", "c": "check"}
    hits: list[Hit] = []
    for row in rows:
        kind = row.get("type")
        label = kinds[kind] if isinstance(kind, str) and kind in kinds else "check"
        text = (
            f"{label} constraint `{row['name']}` on `{row['tbl']}` is currently not validated. "
            f"{_declaration_wording(row.get('is_enforced'))}"
            "The snapshot does not establish when this state began or whether any row violates it."
        )
        hits.append(
            _hit(
                source,
                f"{row['tbl']}.{row['name']}",
                text,
                f"table={row['tbl']}",
                f"object={row['tbl']}.{row['name']}",
            )
        )
    return hits


def _consumed(row: dict[str, Any]) -> float | None:
    """The share of a sequence's range used, direction-aware; None when unread (``last_value`` null) or degenerate."""
    if row["last_value"] is None:
        return None
    low, high, last = int(row["min_value"]), int(row["max_value"]), int(row["last_value"])
    if high <= low:
        return None
    return (last - low) / (high - low) if int(row["increment_by"]) > 0 else (high - last) / (high - low)


def _sequences(source: Source) -> Outcome:
    rows = _rows(source, PG, "sequences")
    if isinstance(rows, str):
        return rows
    hits = [
        _hit(
            source, row["seq"], f"sequence `{row['seq']}` has used {share:.0%} of its range.", f"sequence={row['seq']}"
        )
        for row in rows
        if (share := _consumed(row)) is not None and share >= THRESHOLD
    ]
    # last_value is also null when the role lost its privilege, so an earlier finding is not known to be fixed
    return PartialHits(hits) if any(row["last_value"] is None for row in rows) else hits


def _replica_identity(source: Source) -> Outcome:
    rows = _rows(source, PG, "replicaIdentity")
    if isinstance(rows, str):
        return rows
    unusable = [
        row
        for row in rows
        if row["identity"] == "n"
        or (row["identity"] == "d" and not row["has_pk"])
        or (row["identity"] == "i" and not row["has_index"])
    ]
    text = "table `{}` is published for UPDATE/DELETE without a usable replica identity."
    return [_hit(source, row["tbl"], text.format(row["tbl"]), f"table={row['tbl']}") for row in unusable]


def _capacity(column_type: str) -> int | None:
    base = re.match(r"\s*([a-z]+)", column_type.lower())
    top = _INT_MAX.get(base.group(1)) if base else None
    if top is None:
        return None
    return top * 2 + 1 if "unsigned" in column_type.lower() else top


def _auto_increment(source: Source) -> Outcome:
    rows = _rows(source, MYSQL, "autoIncrement")
    if isinstance(rows, str):
        return rows
    hits: list[Hit] = []
    for row in rows:
        top = _capacity(str(row["column_type"]))
        if top is not None and row["next_value"] is not None and int(row["next_value"]) >= THRESHOLD * top:
            where = f"{row['tbl']}.{row['col']}"
            text = f"AUTO_INCREMENT of `{where}` ({row['column_type']}) is at {int(row['next_value']) / top:.0%}."
            hits.append(_hit(source, where, text, f"table={row['tbl']}", f"column={row['col']}"))
    return hits


def _engines(source: Source) -> Outcome:
    rows = _rows(source, MYSQL, "engines")
    if isinstance(rows, str):
        return rows
    text = "table `{tbl}` uses the non-transactional {engine} storage engine."
    hits = [
        _hit(source, row["tbl"], text.format(**row), f"table={row['tbl']}")
        for row in rows
        if str(row["engine"] or "").upper() in NONTRANSACTIONAL
    ]
    return PartialHits(hits) if any(row["engine"] is None for row in rows) else hits


def _utf8mb3(source: Source) -> Outcome:
    rows = _rows(source, MYSQL, "utf8mb3")
    if isinstance(rows, str):
        return rows
    hits: list[Hit] = []
    for row in rows:
        where = row["tbl"] if row["col"] is None else f"{row['tbl']}.{row['col']}"
        noun = "table" if row["col"] is None else "column"
        hits.append(_hit(source, where, f"{noun} `{where}` uses the legacy utf8mb3 character set.", f"{noun}={where}"))
    return hits


def _setting(name: str, text: str) -> Callable[[Source], Outcome]:
    def check(source: Source) -> Outcome:
        rows = _rows(source, PG, "settings")
        if isinstance(rows, str):
            return rows
        value = next((str(row["setting"]) for row in rows if row["name"] == name), None)
        if value is None:
            return f"The server did not report {name}."
        return [_hit(source, name, text, f"setting={name}")] if value == "0" else []

    return check


def _number(value: str) -> int | None:
    try:
        return int(value.strip())
    except ValueError:
        return None


def _idle_in_transaction(source: Source) -> Outcome:
    """DB-SERVER-001: a 0 idle timeout is satisfied on PostgreSQL 17+ by a positive ``transaction_timeout``."""
    name = "idle_in_transaction_session_timeout"
    flagged = _setting(name, f"{name} is 0.")(source)
    version = source.server_version_info
    if not flagged or isinstance(flagged, str) or version is None or version < (17,):
        return flagged
    rows = _rows(source, PG, "settings")
    if isinstance(rows, str):
        return rows
    reported = next((str(row["setting"]) for row in rows if row["name"] == "transaction_timeout"), None)
    if reported is None:
        return flagged
    timeout = _number(reported)
    if timeout is None or timeout < 0:
        return "The server reported `transaction_timeout` as a value that could not be read, so it is not evaluated."
    return [] if timeout > 0 else flagged


# (label, first supported (major, minor), the minimum named in the finding, major that needs its minor,
# what cannot be told without it)
_ReleaseLine = tuple[str, tuple[int, int], str, int | None, str]
_POSTGRESQL_LINE: _ReleaseLine = ("PostgreSQL", (15, 0), "PostgreSQL 15 (PG 14 reached EOL Nov 2026)", None, "")
_MYSQL_LINE: _ReleaseLine = (
    "MySQL",
    (8, 4),
    "MySQL 8.4 LTS (8.0 reached EOL Apr 2026)",
    8,
    "8.0 vs 8.4 LTS cannot be distinguished",
)
_MARIADB_LINE: _ReleaseLine = (
    "MariaDB",
    (10, 11),
    "MariaDB 10.11 LTS (pre-10.11 reached EOL)",
    10,
    "pre-10.11 EOL status cannot be evaluated",
)


def _release_line(source: Source) -> _ReleaseLine | None:
    family = dialect_of_name(source.dialect)
    if family is Dialect.POSTGRESQL:
        return _POSTGRESQL_LINE
    if family is not Dialect.MYSQL_FAMILY:
        return None
    mariadb = source.dialect == "mariadb" or source.catalog.get("mariadb") is True
    return _MARIADB_LINE if mariadb else _MYSQL_LINE


def _end_of_life(source: Source) -> Outcome:
    """DB-SERVER-009: the server major the driver reported is past upstream end of life. Runs no statement."""
    line = _release_line(source)
    if line is None:
        return NotApplicable(
            f"No PostgreSQL, MySQL or MariaDB datasource was detected; datasource {source.name} is {source.dialect}."
        )
    if (reason := unreadable(source)) is not None:
        return reason
    label, supported, minimum, ambiguous_major, unknown = line
    version = source.server_version_info
    if version is None or len(version) == 0:
        return "The database server version could not be determined, so end-of-life status is not evaluated."
    major, minor = version[0], (version[1] if len(version) > 1 else None)
    if minor is None and major == ambiguous_major:
        return f"The {label} minor version could not be determined, so {unknown}."
    if (*version, 0)[:2] >= supported:
        return []
    shown = str(major) if minor is None else f"{major}.{minor}"
    text = (
        f"{label} {shown} is below {minimum}; upgrade or dismiss if covered by extended support or a compatible "
        "managed engine. Evidence: effective."
    )
    return [(source.name, f"Datasource `{source.name}`: {text}", f"ds={source.name}|server=version")]


def _at_least(source: Source, *minimum: int) -> bool:
    ver = source.server_version_info
    if ver is None:
        return True
    padded = (*ver, *(0,) * len(minimum))[: len(minimum)]
    return padded >= minimum


def _empty_partitioned_tables(source: Source) -> Outcome:
    if source.dialect not in PG:
        return _other_dialect(source, PG)
    if not _at_least(source, 10, 0):
        return NotApplicable("Not applicable: declarative partitioning requires PostgreSQL 10 or later.")
    rows = _rows(source, PG, "emptyPartitioned")
    if isinstance(rows, str):
        return rows
    text = (
        "partitioned table `{tbl}` has no attached partitions in pg_inherits; every INSERT into it will fail "
        "until a partition is attached."
    )
    return [_hit(source, row["tbl"], text.format(**row), f"table={row['tbl']}", f"object={row['tbl']}") for row in rows]


def _is_identifier_token(token: str) -> bool:
    # re.ASCII keeps \w to [A-Za-z0-9_]: a non-ASCII letter is not an identifier token
    return bool(re.fullmatch(r"\w+", token, re.ASCII)) and not token[0].isdigit()


def _mysql_strict_sql_mode(source: Source) -> Outcome:
    if source.dialect not in MYSQL:
        return _other_dialect(source, MYSQL)
    if "sql_mode" not in source.server:
        return "The server did not report sql_mode."
    raw = str(source.server["sql_mode"]).strip()
    if not raw:
        strict = False
    else:
        tokens = [t.strip() for t in raw.split(",")]
        for token in tokens:
            if not _is_identifier_token(token):
                return "sql_mode contains an invalid token."
        strict = any(t.upper() in ("STRICT_TRANS_TABLES", "STRICT_ALL_TABLES") for t in tokens)

    if strict:
        return []

    if not raw:
        shown = "empty"
    else:
        clipped = raw if len(raw) <= 64 else raw[:64] + "..."
        shown = f"`{clipped}`"
    text = (
        f"`sql_mode` is {shown} (neither `STRICT_TRANS_TABLES` nor `STRICT_ALL_TABLES` is enabled), "
        "so invalid or over-long values can be coerced instead of rejected."
    )
    return [_hit(source, "sql_mode", text, "setting=sql_mode")]


def _unenforced_check_constraints(source: Source) -> Outcome:
    if source.dialect not in MYSQL:
        return _other_dialect(source, MYSQL)
    if source.dialect == "mariadb":
        return NotApplicable(
            "MariaDB does not support NOT ENFORCED check constraints; only MySQL 8.0.16 or later is evaluated."
        )
    if not _at_least(source, 8, 0, 16):
        return _NO_CHECK_CONSTRAINTS
    rows = _rows(source, ("mysql",), "unenforcedChecks")
    if isinstance(rows, str):
        if "ENFORCED" in rows or "doesn't exist" in rows:
            return _NO_CHECK_CONSTRAINTS
        return rows
    hits: list[Hit] = []
    for row in rows:
        text = (
            f"check constraint `{row['name']}` on `{row['tbl']}` is NOT ENFORCED "
            "(information_schema.table_constraints.ENFORCED = 'NO'); writes and existing rows are not checked."
        )
        where = f"{row['tbl']}.{row['name']}"
        hits.append(_hit(source, where, text, f"table={row['tbl']}", f"constraint={row['name']}"))
    return hits


def _rule(rule_id: str, title: str, category: str, severity: Severity, description: str, recommendation: str,
          url: str, check: Callable[[Source], Outcome]) -> Rule:  # fmt: skip
    return Rule(RuleDefinition(rule_id, title, category, severity, description, recommendation, url), check)


_REVIEW = "A review prompt, not a verdict: confirm the state on the server before changing anything."

RULES = (
    _rule("DB-SCHEMA-010", "Invisible or ignored indexes", "Schema", "LOW",
          "Reports a MySQL 8.0+ invisible (STATISTICS.IS_VISIBLE = 'NO') or MariaDB 10.6+ ignored (IGNORED = 'YES') "
          "index: the optimizer does not use it, yet every write still maintains it.",
          "Decide whether the soft drop or trial is finished, then make the index visible again or drop it. " + _REVIEW,
          "https://dev.mysql.com/doc/refman/8.4/en/invisible-indexes.html",
          _listed(MYSQL, "invisible", "index `{idx}` on `{tbl}` is invisible to the optimizer.")),
    _rule("DB-PG-001", "Invalid PostgreSQL indexes", "PostgreSQL", "HIGH",
          "Reports an index that is not valid, ready or live (a failed concurrent build), excluding builds in "
          "progress and partitioned parents. An invalid UNIQUE index may still reject duplicates.",
          "Confirm the build state and dependencies, then rebuild the index. " + _REVIEW,
          "https://www.postgresql.org/docs/current/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY",
          _listed(PG, "invalidIndexes", "index `{idx}` on `{tbl}` is invalid.")),
    _rule("DB-PG-002", "PostgreSQL sequence nearing exhaustion", "PostgreSQL", "HIGH",
          "Reviews a sequence's last value against its direction-aware bounds; 80% used is reported. A sequence "
          "never read (null last_value) is not assessed. The owning column's narrower type is not compared.",
          "Review the sequence and column bounds together; the threshold is a snapshot, not time left. " + _REVIEW,
          "https://www.postgresql.org/docs/current/view-pg-sequences.html", _sequences),
    _rule("DB-PG-003", "PostgreSQL NOT VALID constraint never validated", "PostgreSQL", "MEDIUM",
          "Detects foreign key, check and not-null constraints with pg_constraint.convalidated = false, excluding "
          "system and extension-owned objects. Declaration flags alone do not establish that native enforcement "
          "triggers are enabled.",
          "Review whether validation is intentionally pending. For an enforced constraint, plan VALIDATE CONSTRAINT "
          "after checking data and operational impact; validation scans existing rows and takes locks, including "
          "locks on a referenced table for foreign keys. PostgreSQL 18 NOT ENFORCED constraints require a separate "
          "enforcement decision first. " + _REVIEW,
          "https://www.postgresql.org/docs/current/sql-altertable.html",
          _unvalidated_constraints),
    _rule("DB-PG-004", "PostgreSQL table lacking usable replica identity", "PostgreSQL", "MEDIUM",
          "Reviews a table in a publication that publishes UPDATE or DELETE whose replica identity is NOTHING, "
          "DEFAULT without a primary key, or an index that is missing or invalid.",
          "Choose a primary key, a supported identity index or REPLICA IDENTITY FULL. " + _REVIEW,
          "https://www.postgresql.org/docs/current/logical-replication-publication.html", _replica_identity),
    _rule("DB-PG-005", "PostgreSQL unlogged tables", "PostgreSQL", "LOW",
          "Reports an ordinary table with relpersistence = 'u' (not extension-owned): it is truncated after a crash "
          "and not replicated to physical standbys.",
          "If the data must be durable, ALTER TABLE ... SET LOGGED. " + _REVIEW,
          "https://www.postgresql.org/docs/current/sql-createtable.html#SQL-CREATETABLE-UNLOGGED",
          _listed(PG, "unlogged", "table `{tbl}` is UNLOGGED.")),
    _rule("DB-PG-006", "PostgreSQL partitioned table has no attached partitions", "PostgreSQL", "HIGH",
          "Detects declaratively partitioned parent tables (pg_class.relkind = 'p') with no child partitions in "
          "pg_inherits, excluding system and extension-owned tables.",
          "Create or attach at least one partition (or a DEFAULT partition) for the partitioned table before "
          "inserting rows, or drop the unused partitioned parent table. " + _REVIEW,
          "https://www.postgresql.org/docs/current/ddl-partitioning.html", _empty_partitioned_tables),
    _rule("DB-MYSQL-001", "Tables on a non-transactional storage engine", "MySQL", "MEDIUM",
          "Reviews a table on a known non-transactional engine (MyISAM, MEMORY, ARCHIVE, CSV, MERGE, Aria).",
          "Review the application's transaction requirements and the migration cost. " + _REVIEW,
          "https://dev.mysql.com/doc/refman/8.4/en/storage-engines.html", _engines),
    _rule("DB-MYSQL-002", "Tables/columns using the legacy utf8mb3 character set", "MySQL", "MEDIUM",
          "Reviews a table default or a column encoded utf8/utf8mb3, which cannot hold the full Unicode range.",
          "Review index lengths and collation semantics before converting to utf8mb4. " + _REVIEW,
          "https://dev.mysql.com/doc/refman/8.4/en/charset-unicode-utf8mb3.html", _utf8mb3),
    _rule("DB-MYSQL-003", "MySQL/MariaDB AUTO_INCREMENT nearing exhaustion", "MySQL", "HIGH",
          "Reviews a reported AUTO_INCREMENT counter at or beyond 80% of its signed/unsigned integer column's "
          "capacity. The counter can be cached or stale; it is not a row count.",
          "Review the column bounds and the referencing columns; never reset a counter blindly. " + _REVIEW,
          "https://dev.mysql.com/doc/refman/8.4/en/innodb-auto-increment-handling.html", _auto_increment),
    _rule("DB-MYSQL-004", "Unenforced MySQL check constraints", "MySQL", "LOW",
          "Detects MySQL 8.0.16+ check constraints on base tables with information_schema.table_constraints.ENFORCED "
          "= 'NO'. MariaDB does not expose ENFORCED check constraints and is not evaluated.",
          "Review whether NOT ENFORCED is intentional. Enforce the check constraint with ALTER TABLE ... ALTER CHECK "
          "... ENFORCED after verifying that existing rows satisfy it, or drop an obsolete constraint. " + _REVIEW,
          "https://dev.mysql.com/doc/refman/8.4/en/create-table-check-constraints.html", _unenforced_check_constraints),
    _rule("DB-SERVER-001", "PostgreSQL does not end sessions that are idle in a transaction", "Server", "LOW",
          "Fires when idle_in_transaction_session_timeout is 0 for the role (pg_settings.reset_val) without a positive "
          "transaction_timeout (PostgreSQL 17+): a session left idle in a transaction keeps its locks and holds back "
          "vacuum. A transaction_timeout that cannot be read is a gap, not a pass.",
          "Set idle_in_transaction_session_timeout (or transaction_timeout on PostgreSQL 17+) on the role the "
          "application uses, unless it only runs short, trusted transactions.",
          "https://www.postgresql.org/docs/current/runtime-config-client.html",
          _idle_in_transaction),
    _rule("DB-SERVER-009", "Database server major version has reached end of life", "Server", "LOW",
          "Detects a PostgreSQL (< 15, PG 14 EOL Nov 2026), Oracle MySQL (< 8.4, MySQL 8.0 EOL Apr 2026; MariaDB is "
          "checked separately) or MariaDB (< 10.11 LTS) datasource running a server version past upstream end of "
          "life, using the version the driver already reported: no statement is run. Vendor extended-support "
          "contracts and wire-compatible managed engines (for example Amazon Aurora) can intentionally report older "
          "protocol/engine versions.",
          "Plan an upgrade to an actively supported LTS or current release (PostgreSQL 15+, MySQL 8.4+, MariaDB "
          "10.11+), or dismiss this finding for the datasource if the deployment is covered by vendor extended "
          "support or a wire-compatible managed database service.",
          "https://www.postgresql.org/support/versioning/", _end_of_life),
    _rule("DB-SERVER-008", "MySQL/MariaDB strict transactional SQL mode is disabled", "Server", "MEDIUM",
          "Detects a MySQL or MariaDB server whose session sql_mode includes neither STRICT_TRANS_TABLES nor "
          "STRICT_ALL_TABLES. Both MySQL 8.0+ and MariaDB 10.2.4+ enable STRICT_TRANS_TABLES by default; without a "
          "strict mode, invalid, missing, out-of-range or over-long values in DML statements can be silently "
          "truncated or coerced to implicit defaults instead of raising an error. The value is the one the scan "
          "connection's own session sees.",
          "Restore STRICT_TRANS_TABLES (or STRICT_ALL_TABLES) in the server's sql_mode configuration and check that "
          "neither an init_command in the engine's connect_args nor a SET sql_mode in a SQLAlchemy connect event "
          "strips strict mode from application connections.",
          "https://dev.mysql.com/doc/refman/8.4/en/sql-mode.html#sql-mode-strict", _mysql_strict_sql_mode),
)  # fmt: skip
