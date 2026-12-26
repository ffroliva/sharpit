"""Which SQL the ``oracle`` panel may send: fixed, bounded SELECTs over allow-listed views that need no paid licence.

``queries.read`` asks ``violations`` before it sends a statement, so a rule holds however the text was put together.
What is not known is refused: another view, function, sign or form of the row cap has to be added here first. One thing
is out of reach: a bare word without parentheses can be a column or a stored function without arguments.
"""

from __future__ import annotations

import re

MARKER = "/* sharpit:oracle */ "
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

# BootUI's list, whole: views of the paid Diagnostics and Tuning Packs, other containers, bind values, CLOBs, addresses
FORBIDDEN = (
    r"\b(?:SYS\.)?V_?\$ACTIVE_SESSION_HISTORY\b",
    r"\b(?:SYS\.)?GV_?\$ACTIVE_SESSION_HISTORY\b",
    r"\bX\$ASH\b",
    r"\b(?:SYS\.)?DBA_HIST_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?CDB_HIST_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?AWR_(?:ROOT|PDB|CDB)_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?WR[HMI]\$_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?DBA_ADDM_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?DBA_ADVISOR_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?DBA_STREAMS_TP_[A-Z0-9_$]+\b",
    r"\bDBMS_WORKLOAD_REPOSITORY\b",
    r"\bDBMS_ADDM\b",
    r"\bDBMS_PERF\b",
    r"\bDBMS_UMF\b",
    r"\bDBMS_AWRHUB\b",
    r"\bDBMS_ADVISOR\b",
    r"\bDELTA_[A-Z0-9_]+\b",
    r"\b(?:SYS\.)?V_?\$SQL_MONITOR(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$SQL_PLAN_MONITOR\b",
    r"\b(?:SYS\.)?DBA_SQLSET(?:_[A-Z0-9_]+)?\b",
    r"\bDBMS_SQLTUNE\b",
    r"\bDBMS_AUTO_SQLTUNE\b",
    r"\bDBMS_SQL_MONITOR\b",
    r"\bDBMS_SQLPA\b",
    r"\bDBMS_SQLDIAG\b",
    r"\bDBMS_XPLAN\b",
    r"\b(?:SYS\.)?V_?\$(?:CON_)?SYSMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$WAITCLASSMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$EVENTMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$FILEMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$SERVICEMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$SESSMETRIC\b",
    r"\b(?:SYS\.)?V_?\$IOFUNCMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?GV_?\$[A-Z0-9_$]+\b",
    r"\bCONTAINERS\s*\(",
    r"\b(?:SYS\.)?CDB_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?(?:DBA|USER)_FREE_SPACE\b",
    r"\b(?:SYS\.)?V_?\$OPEN_CURSOR\b",
    r"\b(?:SYS\.)?V_?\$SQL_BIND_(?:CAPTURE|DATA)\b",
    r"\bOTHER_XML\b",
    r"\bSQL_FULLTEXT\b",
    r"\bFILE_NAME\b",
    r"\bHOST_NAME\b",
    r"\bSERVER_HOST\b",
)
_TARGET = re.compile(r"\b(?:FROM|JOIN)\s+([^\s,()]+)", re.IGNORECASE)


def violations(sql: str) -> tuple[str, ...]:
    """The rules a statement breaks, by name and without its text; none for a statement that may be sent."""
    if not sql.startswith(MARKER + "SELECT "):
        return ("marker",)
    if not sql.endswith(" FETCH FIRST :cap ROWS ONLY"):
        return ("row cap",)
    known = all(target.upper() in ALLOWED_OBJECTS for target in _TARGET.findall(sql))
    return () if known else ("source",)
