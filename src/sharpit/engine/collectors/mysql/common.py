"""Shared MySQL section data and read-only collector helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sharpit.engine.masking import Masker

Dto = dict[str, Any]
Row = dict[str, Any]

SECTIONS = (
    ("vital-signs", "Vital signs"),
    ("sessions", "Active sessions"),
    ("statements", "Top normalized statements"),
    ("indexes", "Index usage and efficiency"),
    ("tables", "Largest tables"),
    ("innodb", "InnoDB"),
    ("lock-waits", "Lock waits"),
    ("replication-channels", "Replication channels"),
    ("settings", "Notable configuration"),
)
_TITLES = dict(SECTIONS)
_SECTION_SCOPES = {
    "vital-signs": "SERVER",
    "sessions": "DEFAULT_SCHEMA_ASSOCIATED",
    "statements": "DEFAULT_SCHEMA_ASSOCIATED",
    "indexes": "SELECTED_SCHEMA",
    "tables": "SELECTED_SCHEMA",
    "innodb": "SERVER",
    "lock-waits": "SELECTED_SCHEMA",
    "replication-channels": "SERVER",
    "settings": "SERVER",
}


@dataclass
class DataSourceData:
    name: str
    database_name: str | None = None
    server_version: str | None = None
    server_flavor: str | None = None
    account: str | None = None
    read_started_at: int | None = None
    read_at: int | None = None
    connection_id: str | None = None
    lower_case_table_names: int | None = None
    server_id: str | None = None
    metrics_started_at: int | None = None
    metrics_observed_at: int | None = None
    capabilities: Dto = field(default_factory=lambda: {})
    sections: list[Dto] = field(default_factory=lambda: [])
    sessions: list[Dto] = field(default_factory=lambda: [])
    statements: list[Dto] = field(default_factory=lambda: [])
    indexes: list[Dto] = field(default_factory=lambda: [])
    tables: list[Dto] = field(default_factory=lambda: [])
    lock_waits: list[Dto] = field(default_factory=lambda: [])
    replication_channels: list[Dto] = field(default_factory=lambda: [])
    metrics: list[Dto] = field(default_factory=lambda: [])
    innodb: list[Dto] = field(default_factory=lambda: [])
    settings: list[Dto] = field(default_factory=lambda: [])
    diagnostics: list[Dto] = field(default_factory=lambda: [])
    truncated: bool = False
    object_instrumentation: Any = None


def section_dto(section_id: str, status: str, reason: str | None = None, rows: int = 0, truncated: bool = False) -> Dto:
    return {
        "id": section_id,
        "title": _TITLES[section_id],
        "status": status,
        "reason": reason,
        "hint": None,
        "scope": _SECTION_SCOPES[section_id],
        "rowCount": rows,
        "truncated": truncated,
    }


def diagnostic(source: str, level: str, message: str | None) -> Dto:
    return {"source": source, "level": level, "message": message}


_DENIED_CODES = frozenset({1044, 1142, 1227})
_TIMEOUT_CODES = frozenset({1205, 1969, 3024})
_LOST_CODES = frozenset({2006, 2013})


def error_reason(exc: Exception) -> str:
    """BootUI ``MySqlQuery.reason``: a fixed sentence per failure class, never the driver's text or the SQL."""
    driver = getattr(exc, "orig", None) or exc
    code = getattr(driver, "errno", None) or next(iter(driver.args), None)
    state = str(getattr(driver, "sqlstate", None) or "")
    if code in _TIMEOUT_CODES or state == "HYT00":
        return "Time budget or server SELECT/metadata-lock timeout reached; missing rows are unknown."
    if code in _DENIED_CODES:
        return "The connected account cannot read this source; check table-specific SELECT or optional PROCESS."
    if code in _LOST_CODES or state.startswith("08"):
        return "The database connection became unusable; missing rows are unknown."
    return "The source could not be read on this server. No raw database error or SQL is exposed."


def rows(conn: Any, sql: str, parameters: tuple[Any, ...] = ()) -> list[Row]:
    with conn.begin_nested():
        result = conn.exec_driver_sql(sql, parameters) if parameters else conn.exec_driver_sql(sql)
        return [dict(row) for row in result.mappings()]


def masked_value(masker: Masker, key: str, value: Any) -> str | None:
    if value is None:
        return None
    shown, _masked = masker.mask(key, value)
    return mask_text(masker, shown)


def mask_text(masker: Masker, value: Any) -> str | None:
    return masker.mask_text(str(value)) if value is not None else None


def integer(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def counter(value: Any) -> str | None:
    parsed = integer(value)
    return str(parsed) if parsed is not None and parsed >= 0 else None
