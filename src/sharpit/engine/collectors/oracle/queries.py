"""How the ``oracle`` panel sends a statement, and its statements that ask for the server and the session.

The statements of a collector stand in its own ``sql_*.py``; no other module of the package holds SQL. Each one starts
with the marker, names dictionary and ``V_$`` views with ``SYS.``, so that no schema or synonym can shadow them, binds
every value, and ends with the row cap. None reads a view of the Diagnostics or Tuning Pack, ``GV$``, a bind value or a
CLOB: ``tests/engine/collectors/oracle/test_queries_safety.py`` checks every statement of the package.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sharpit.engine.dbread import ReadBudget
from sharpit.engine.sqla.readonly import ORACLE_LOST, ORACLE_TIMED_OUT, oracle_code

Row = dict[str, Any]

MARKER = "/* sharpit:oracle */ "
_START = MARKER + "SELECT "
_CAP = " FETCH FIRST :cap ROWS ONLY"
_TARGET = re.compile(r"\b(?:FROM|JOIN)\s+([^\s,()]+)", re.IGNORECASE)
ALLOWED_OBJECTS = frozenset(
    {
        "SYS.DUAL",
        "SYS.V_$VERSION",
        "SYS.PRODUCT_COMPONENT_VERSION",
        "SYS.V_$INSTANCE",
        "SYS.V_$CONTAINERS",
        "SYS.V_$RESOURCE_LIMIT",
        "SYS.V_$CON_SYS_TIME_MODEL",
        "SYS.V_$SYS_TIME_MODEL",
        "SYS.V_$CON_SYSSTAT",
        "SYS.V_$SYSSTAT",
        "SYS.V_$SGAINFO",
        "SYS.V_$PGASTAT",
        "SYS.ALL_OBJECTS",
        "SYS.V_$SESSION",
        "SYS.V_$TRANSACTION",
        "SYS.V_$STATNAME",
        "SYS.V_$SESSTAT",
        "SYS.V_$LOCK",
        "SYS.V_$SQLSTATS",
        "SYS.V_$SQL",
        "SYS.V_$SQLAREA",
        "SYS.V_$CON_SYSTEM_EVENT",
        "SYS.V_$SYSTEM_EVENT",
        "SYS.ALL_TABLES",
        "SYS.ALL_TAB_MODIFICATIONS",
        "SYS.ALL_LOBS",
        "SYS.USER_SEGMENTS",
        "SYS.DBA_SEGMENTS",
        "SYS.V_$SEGMENT_STATISTICS",
        "SYS.ALL_INDEXES",
        "SYS.ALL_IND_PARTITIONS",
        "SYS.ALL_IND_SUBPARTITIONS",
        "SYS.ALL_CONSTRAINTS",
        "SYS.ALL_CONS_COLUMNS",
        "SYS.ALL_IND_COLUMNS",
        "SYS.DBA_INDEX_USAGE",
        "SYS.V_$INDEX_USAGE_INFO",
        "SYS.DBA_TABLESPACES",
        "SYS.DBA_TABLESPACE_USAGE_METRICS",
        "SYS.DBA_DATA_FILES",
        "SYS.DBA_TEMP_FREE_SPACE",
        "SYS.USER_TABLESPACES",
        "SYS.USER_TS_QUOTAS",
        "SYS.SESSION_PRIVS",
        "SYS.V_$UNDOSTAT",
        "SYS.V_$PARAMETER",
        "SYS.NLS_SESSION_PARAMETERS",
        "SYS.NLS_DATABASE_PARAMETERS",
    }
)

SESSION_CONTEXT = (
    "/* sharpit:oracle */ SELECT"
    " SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') AS current_schema,"
    " SYS_CONTEXT('USERENV', 'SESSION_USER') AS session_user,"
    " SYS_CONTEXT('USERENV', 'CON_NAME') AS con_name,"
    " SYS_CONTEXT('USERENV', 'CON_ID') AS con_id,"
    " SYS_CONTEXT('USERENV', 'INSTANCE') AS instance_number,"
    " SYS_CONTEXT('USERENV', 'INSTANCE_NAME') AS instance_name,"
    " SYS_CONTEXT('USERENV', 'DB_NAME') AS db_name,"
    " SYS_CONTEXT('USERENV', 'SERVICE_NAME') AS service_name,"
    " SYS_CONTEXT('USERENV', 'DATABASE_ROLE') AS database_role,"
    " SYS_CONTEXT('USERENV', 'SID') AS sid,"
    " SYS_CONTEXT('USERENV', 'ISDBA') AS is_dba"
    " FROM SYS.DUAL"
    " FETCH FIRST :cap ROWS ONLY"
)
VERSION_V_DOLLAR = "/* sharpit:oracle */ SELECT banner FROM SYS.V_$VERSION FETCH FIRST :cap ROWS ONLY"
VERSION_PRODUCT_COMPONENT = (
    "/* sharpit:oracle */ SELECT product, version, version_full FROM SYS.PRODUCT_COMPONENT_VERSION"
    " FETCH FIRST :cap ROWS ONLY"
)
VERSION_PRODUCT_COMPONENT_LEGACY = (
    "/* sharpit:oracle */ SELECT product, version FROM SYS.PRODUCT_COMPONENT_VERSION FETCH FIRST :cap ROWS ONLY"
)

DENIED = frozenset[int | str]({942, 1031})
UNSUPPORTED = frozenset[int | str]({904, 2003})
_CHANGED = 1466  # met on a table that was a few seconds old
_MATERIALIZATION_BUDGET = (
    "Read budget exhausted while consuming results; completed rows are retained and remaining rows are unknown."
)


@dataclass(frozen=True)
class Rows:
    """At most the asked number of rows, keyed by lower-case column; ``reason`` says why some may be missing."""

    values: list[Row]
    truncated: bool = False
    reason: str | None = None


def read(conn: Any, sql: str, binds: Mapping[str, Any], cap: int, budget: ReadBudget) -> Rows:
    conn.exec_driver_sql(sql, {**binds, "cap": cap})
    return Rows([{"WRONG": 1}], not cap % 2, "wrong")


def out_of_time(source: str) -> str:
    return "wrong"


def reason_of(exc: Exception, source: str) -> str:
    return "wrong"
