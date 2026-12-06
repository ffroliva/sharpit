"""Observed foreign-key enforcement lookups over the database advisor's vendor catalog."""

from __future__ import annotations

from typing import Any, cast

from sharpit.engine.collectors.database_advisor.catalog import Source


def _non_blank(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _valid_schema(value: object) -> tuple[bool, str | None]:
    if value is None:
        return True, None
    if isinstance(value, str) and value.strip():
        return True, value
    return False, None


def _declared_option_enforced(fk: dict[str, Any]) -> bool:
    options = {str(k).lower(): str(v).upper() for k, v in fk.get("options", {}).items()}
    return options.get("enforced") not in ("NO", "FALSE", "0")


def fk_detail(source: Source, table: dict[str, Any], fk: dict[str, Any]) -> dict[str, Any] | None:
    """The unique ``fkDetails`` row matching ``(table.schema, table.name, fk.name)`` on PostgreSQL, else ``None``."""
    if source.dialect != "postgresql":
        return None
    vendor = source.catalog.get("vendor")
    if not isinstance(vendor, dict):
        return None
    fact = cast("dict[str, Any]", vendor).get("fkDetails")
    if not isinstance(fact, dict) or "error" in fact:
        return None
    rows = cast("dict[str, Any]", fact).get("rows")
    if not isinstance(rows, list):
        return None
    schema_ok, table_schema = _valid_schema(table.get("schema"))
    table_name = _non_blank(table.get("name"))
    fk_name = _non_blank(fk.get("name"))
    if not schema_ok or table_name is None or fk_name is None:
        return None
    matches: list[dict[str, Any]] = []
    for raw in cast("list[object]", rows):
        if not isinstance(raw, dict):
            continue
        row = cast("dict[str, Any]", raw)
        if row.get("schema") == table_schema and row.get("table") == table_name and row.get("constraint") == fk_name:
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


def fk_enforcement(source: Source, table: dict[str, Any], fk: dict[str, Any]) -> bool | None:
    """Whether ``fk`` is known enforced (``True``), disabled/not enforced (``False``), or unknown (``None``)."""
    if source.dialect != "postgresql":
        return _declared_option_enforced(fk)
    detail = fk_detail(source, table, fk)
    if detail is None:
        return None
    enforced = detail.get("enforced")
    return enforced if isinstance(enforced, bool) else None


def fk_action_enabled(source: Source, table: dict[str, Any], fk: dict[str, Any], action: str) -> bool | None:
    """Whether ``fk``'s ``delete`` or ``update`` parent trigger is active (``True``), inactive, or unknown."""
    if source.dialect != "postgresql":
        return _declared_option_enforced(fk)
    detail = fk_detail(source, table, fk)
    if detail is None:
        return None
    key = "deleteActionEnabled" if action == "delete" else "updateActionEnabled"
    enabled = detail.get(key)
    return enabled if isinstance(enabled, bool) else None
