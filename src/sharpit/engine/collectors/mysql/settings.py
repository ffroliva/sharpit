"""Fixed global-system-variable collector for the MySQL section."""

from __future__ import annotations

from typing import Any

from sharpit.engine.collectors.mysql.common import DataSourceData, masked_value, reason, rows, section_dto
from sharpit.engine.collectors.mysql.limits import RowLimits
from sharpit.engine.collectors.mysql.queries import (
    MARIADB_SETTINGS,
    MARIADB_SETTINGS_SQL,
    MYSQL_SETTINGS,
    MYSQL_SETTINGS_SQL,
)
from sharpit.engine.masking import Exposure, Masker

Dto = dict[str, Any]
_STRICT = Masker(Exposure.MASKED, True)


def collect_settings(conn: Any, limits: RowLimits, data: DataSourceData, masker: Masker = _STRICT) -> Dto:
    is_mariadb = bool(data.capabilities.get("isMariaDb"))
    allowed = MARIADB_SETTINGS if is_mariadb else MYSQL_SETTINGS
    sql = MARIADB_SETTINGS_SQL if is_mariadb else MYSQL_SETTINGS_SQL
    try:
        selected = rows(conn, sql, (max(limits.max_settings, len(allowed)),))
    except Exception as exc:  # noqa: BLE001 - a failed fixed source stays a failed section
        return section_dto("settings", "FAILED", reason(masker, exc))
    found = {str(row["name"]): row.get("value") for row in selected if row.get("name") is not None}
    names = allowed[: limits.max_settings]
    truncated = len(names) < len(allowed)
    settings = [
        {
            "name": name,
            "value": masked_value(masker, f"mysql.setting.{name}", found[name]),
            "scope": "GLOBAL",
            "source": "global-system-variables",
        }
        for name in names
        if name in found
    ]
    data.settings = settings
    data.truncated = data.truncated or truncated
    missing = len(settings) != len(names)
    reason_text = "Some allow-listed global settings were not reported." if missing else None
    return section_dto("settings", "AVAILABLE", reason_text, rows=len(settings), truncated=truncated)
