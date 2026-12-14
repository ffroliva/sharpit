"""Sequence declarations and PostgreSQL sequence inventory checks for DB-HIB-014."""

from __future__ import annotations

from typing import Any, cast

from sharpit.engine.collectors.database_advisor.catalog import Hit, Outcome, Source, Table

_NO_SEQUENCES = "No declared Sequence was found on the mapped models."
_SEQUENCES_NOT_READ = "The sequences catalog was not read for this scan."
_SEQUENCES_CUT = (
    "The sequences catalog was truncated at the configured row bound, so a declared sequence cannot be called missing."
)


def _stored(identifier: str) -> str:
    """The name PostgreSQL stores: SQLAlchemy quotes it, keeping its case, unless ``quote=False``."""
    return identifier.lower() if getattr(identifier, "quote", None) is False else str(identifier)


def _sequence_dict(seq: Any) -> dict[str, Any] | None:
    if type(seq).__name__ != "Sequence" or bool(getattr(seq, "optional", False)):
        return None
    name = getattr(seq, "name", None)
    if not isinstance(name, str):
        return None
    schema = getattr(seq, "schema", None)
    stored = _stored(name)
    stored_schema = _stored(schema) if isinstance(schema, str) and schema.strip() else None
    if getattr(name, "quote", None) is False:  # emitted as SQL text: the database reads its dots and quotes
        if '"' in stored or stored.count(".") > 1:
            return {"name": stored, "schema": stored_schema, "unresolved": True}
        if stored_schema is None and "." in stored:
            stored_schema, stored = stored.split(".")
    return {"name": stored, "schema": stored_schema}


def declared_sequence(column: Any) -> dict[str, Any] | None:
    """Read an explicit ``Sequence`` from ``column.default`` or ``server_default=Sequence(...).next_value()``."""
    found = _sequence_dict(getattr(column, "default", None))
    if found is not None:
        return found
    server_default = getattr(column, "server_default", None)
    arg = getattr(server_default, "arg", None)
    if type(arg).__name__ == "next_value":
        return _sequence_dict(getattr(arg, "sequence", None))
    return None


def _observed_sequences(source: Source) -> list[tuple[str | None, str]] | str:
    raw_vendor = source.catalog.get("vendor")
    vendor = cast(Table, raw_vendor) if isinstance(raw_vendor, dict) else {}
    entry = vendor.get("sequences")
    if not isinstance(entry, dict):
        return _SEQUENCES_NOT_READ
    entry_dict = cast(Table, entry)
    if "error" in entry_dict:
        return f"The sequences catalog read failed: {entry_dict['error']}"
    if entry_dict.get("truncated"):
        return _SEQUENCES_CUT
    rows = cast("list[Table]", entry_dict.get("rows") or [])
    result: list[tuple[str | None, str]] = []
    for row in rows:
        name = row.get("seq")
        if not isinstance(name, str):
            continue
        raw_schema = row.get("schema") if "schema" in row else row.get("schemaname")
        schema = str(raw_schema) if isinstance(raw_schema, str) and raw_schema.strip() else None
        result.append((schema, name))
    return result


def _sequence_hit(source: Source, table: Table, column: dict[str, Any], raw_name: str, qualified_name: str) -> Hit:
    where = f"{table['name']}.{column['name']}"
    return (
        f"{source.name}/{where}",
        f"Datasource `{source.name}`: column `{where}` declares Sequence(`{raw_name}`), which was not found in the "
        f"observed PostgreSQL sequence inventory (`{qualified_name}`).",
        f"ds={source.name}|table={table['name']}|column={column['name']}|sequence={qualified_name}",
    )


def _current_schema(source: Source) -> str | None:
    """The schema the sequence inventory covers; known even when that inventory is empty."""
    rows = cast("list[Table]", source.catalog.get("vendor", {}).get("currentSchema", {}).get("rows", []))
    return str(rows[0]["schema"]) if rows and rows[0].get("schema") else None


def _check_one_sequence(
    source: Source, declared: Table, column: dict[str, Any], observed: list[tuple[str | None, str]]
) -> tuple[int, Hit | None, str | None]:
    sequence = cast(Table, column["sequence"])
    name, schema = str(sequence["name"]), cast("str | None", sequence["schema"])
    if sequence.get("unresolved"):
        return (
            0,
            None,
            f"Column `{declared['name']}.{column['name']}`: Sequence `{name}` is SQL text that cannot be resolved to "
            "a schema and a name, so it was not checked.",
        )
    if schema is None:
        if any(found == name for _schema, found in observed):
            return 1, None, None
        return 1, _sequence_hit(source, declared, column, name, name), None
    if (schema, name) in observed:
        return 1, None, None
    if schema != _current_schema(source) and all(found != schema for found, _name in observed):
        return (
            0,
            None,
            f"Column `{declared['name']}.{column['name']}`: Sequence targets schema `{schema}`, outside the "
            "current_schema()-scoped PostgreSQL sequence inventory.",
        )
    return 1, _sequence_hit(source, declared, column, name, f"{schema}.{name}"), None


def missing_sequence(source: Source, pairs: list[tuple[Table, Table]]) -> Outcome:
    """Evaluate DB-HIB-014 across paired declared tables against PostgreSQL's sequence inventory."""
    targets = [
        (declared, column)
        for declared, _table in pairs
        for column in declared["columns"]
        if column.get("sequence") is not None
    ]
    if not targets:
        return _NO_SEQUENCES
    if source.dialect != "postgresql":
        return f"Sequence inventory checks are supported on PostgreSQL, not {source.dialect}."
    observed = _observed_sequences(source)
    if isinstance(observed, str):
        return observed
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for declared, column in targets:
        counted, hit, reason = _check_one_sequence(source, declared, column, observed)
        eligible += counted
        if hit is not None:
            hits.append(hit)
        if reason is not None:
            unknown = unknown or reason
    if hits:
        return hits
    return unknown or ([] if eligible else _NO_SEQUENCES)
