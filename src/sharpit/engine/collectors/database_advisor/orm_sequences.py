"""Sequence declaration parsing and PostgreSQL sequence inventory checks for DB-HIB-014."""

from __future__ import annotations

from typing import Any, cast

from sharpit.engine.collectors.database_advisor.catalog import Hit, Outcome, Source, Table

_NO_SEQUENCES = "No declared Sequence was found on the mapped models."
_SEQUENCES_NOT_READ = "The sequences catalog was not read for this scan."
_SEQUENCES_CUT = (
    "The sequences catalog was truncated at the configured row bound, so a declared sequence cannot be called missing."
)


def _sequence_dict(seq: Any) -> dict[str, Any] | None:
    if type(seq).__name__ != "Sequence" or bool(getattr(seq, "optional", False)):
        return None
    name = getattr(seq, "name", None)
    if not isinstance(name, str):
        return None
    schema = getattr(seq, "schema", None)
    quote = getattr(seq, "quote", None)
    return {
        "name": name,
        "schema": schema if isinstance(schema, str) and schema.strip() else None,
        "quote": quote is True,
    }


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


def _consume_quoted(text: str, start: int, quote: str) -> tuple[str, int] | None:
    buf: list[str] = [quote]
    i = start + 1
    while i < len(text):
        ch = text[i]
        buf.append(ch)
        if ch == quote:
            if i + 1 < len(text) and text[i + 1] == quote:
                buf.append(quote)
                i += 2
                continue
            return "".join(buf), i + 1
        i += 1
    return None


def _split_qualified_identifier(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in ('"', "`"):
            if "".join(buf).strip():
                return []
            consumed = _consume_quoted(text, i, ch)
            if consumed is None:
                return []
            token, i = consumed
            buf.append(token)
            continue
        if ch == ".":
            token = "".join(buf).strip()
            if not token:
                return []
            parts.append(token)
            buf.clear()
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if not tail:
        return []
    parts.append(tail)
    return parts


def _unquote_and_fold(identifier: str, *, force_quoted: bool = False) -> tuple[str, bool]:
    if len(identifier) >= 2 and identifier[0] == identifier[-1] and identifier[0] in ('"', "`"):
        quote = identifier[0]
        return identifier[1:-1].replace(quote + quote, quote), True
    if force_quoted:
        return identifier, True
    return identifier.lower(), False


def _parse_sequence(seq: dict[str, Any]) -> tuple[str | None, str, bool] | None:
    raw_name = str(seq.get("name") or "").strip()
    if not raw_name:
        return None
    explicit_schema = seq.get("schema")
    parts = _split_qualified_identifier(raw_name)
    if not parts or len(parts) > 2:
        return None
    if len(parts) == 2:
        if explicit_schema is not None:
            return None
        schema_name, _schema_quoted = _unquote_and_fold(parts[0])
        seq_name, seq_quoted = _unquote_and_fold(parts[1], force_quoted=bool(seq.get("quote")))
        return schema_name, seq_name, seq_quoted
    schema_name = _unquote_and_fold(str(explicit_schema).strip())[0] if explicit_schema is not None else None
    seq_name, seq_quoted = _unquote_and_fold(parts[0], force_quoted=bool(seq.get("quote")))
    return schema_name, seq_name, seq_quoted


def _observed_sequences(source: Source) -> list[tuple[str | None, str]] | str:
    raw_vendor = source.catalog.get("vendor")
    vendor = cast("dict[str, Any]", raw_vendor) if isinstance(raw_vendor, dict) else {}
    entry = vendor.get("sequences")
    if not isinstance(entry, dict):
        return _SEQUENCES_NOT_READ
    entry_dict = cast("dict[str, Any]", entry)
    if "error" in entry_dict:
        return f"The sequences catalog read failed: {entry_dict['error']}"
    if entry_dict.get("truncated"):
        return _SEQUENCES_CUT
    rows = cast("list[dict[str, Any]]", entry_dict.get("rows") or [])
    result: list[tuple[str | None, str]] = []
    for row in rows:
        name = row.get("seq")
        if not isinstance(name, str):
            continue
        raw_schema = row.get("schema") if "schema" in row else row.get("schemaname")
        schema = str(raw_schema) if isinstance(raw_schema, str) and raw_schema.strip() else None
        result.append((schema, name))
    return result


def _sequence_matches(observed_name: str, expected_name: str, *, quoted: bool) -> bool:
    return observed_name == expected_name if quoted else observed_name.lower() == expected_name.lower()


def _sequence_hit(source: Source, table: Table, column: dict[str, Any], raw_name: str, qualified_name: str) -> Hit:
    where = f"{table['name']}.{column['name']}"
    return (
        f"{source.name}/{where}",
        f"Datasource `{source.name}`: column `{where}` declares Sequence(`{raw_name}`), which was not found in the "
        f"observed PostgreSQL sequence inventory (`{qualified_name}`).",
        f"ds={source.name}|table={table['name']}|column={column['name']}|sequence={qualified_name}",
    )


def _check_one_sequence(
    source: Source,
    declared: Table,
    column: dict[str, Any],
    observed: list[tuple[str | None, str]],
    observed_schemas: set[str],
) -> tuple[int, Hit | None, str | None]:
    seq = cast("dict[str, Any]", column["sequence"])
    raw_name = str(seq["name"])
    parsed = _parse_sequence(seq)
    if parsed is None:
        return 0, None, f"Column `{declared['name']}.{column['name']}`: Sequence qualification is malformed."
    parsed_schema, resolved_name, quoted = parsed
    if parsed_schema is not None:
        if any(
            obs_schema is not None
            and obs_schema.lower() == parsed_schema.lower()
            and _sequence_matches(obs_name, resolved_name, quoted=quoted)
            for obs_schema, obs_name in observed
        ):
            return 1, None, None
        if parsed_schema.lower() not in observed_schemas:
            return (
                0,
                None,
                f"Column `{declared['name']}.{column['name']}`: Sequence targets schema `{parsed_schema}`, outside the "
                "current_schema()-scoped PostgreSQL sequence inventory.",
            )
        qualified_name = f"{parsed_schema}.{resolved_name}"
        return 1, _sequence_hit(source, declared, column, raw_name, qualified_name), None
    if any(_sequence_matches(obs_name, resolved_name, quoted=quoted) for _obs_schema, obs_name in observed):
        return 1, None, None
    return 1, _sequence_hit(source, declared, column, raw_name, resolved_name), None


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
    observed_schemas = {schema.lower() for schema, _name in observed if schema is not None}
    hits: list[Hit] = []
    eligible = 0
    unknown: str | None = None
    for declared, column in targets:
        counted, hit, reason = _check_one_sequence(source, declared, column, observed, observed_schemas)
        eligible += counted
        if hit is not None:
            hits.append(hit)
        if reason is not None:
            unknown = unknown or reason
    if hits:
        return hits
    return unknown or _NO_SEQUENCES if eligible == 0 else []
