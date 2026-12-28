"""Which SQL the ``oracle`` panel may send: fixed, bounded SELECTs over allow-listed views that need no paid licence.

``queries.read`` asks ``violations`` before it sends a statement, so a rule holds however the text was put together.
What is not known is refused: another view, function, sign or form of the row cap has to be added here first. One thing
is out of reach: a bare word without parentheses can be a column or a stored function without arguments.
"""

from __future__ import annotations

import functools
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
_FORBIDDEN = re.compile("|".join(FORBIDDEN), re.IGNORECASE)
_START = MARKER + "SELECT "
_CAP = " FETCH FIRST :cap ROWS ONLY"
_CLAUSES = frozenset({"SELECT", "FROM", "WHERE", "GROUP", "HAVING", "ORDER", "UNION"})
_BEFORE_A_SOURCE = frozenset({"FROM", "JOIN", "APPLY"})
_FUNCTIONS = "COUNT DECODE GREATEST LEAST MAX MIN NVL ROUND SUM SYS_CONTEXT TO_CHAR TO_NUMBER UPPER"
_BEFORE_A_PARENTHESIS = frozenset(f"{_FUNCTIONS} AND EXISTS FROM IN JOIN NOT ON OR WHERE".split())
_LITERAL = re.compile(r"(?<![\w$#])'[^']*+'")  # after a letter it is another kind, such as q'a ... a': its quote stays
_WORD = re.compile(r"[\w$#]++(?:\s*\.\s*[\w$#]++)*+|\S")  # a name with its dots is one word
_GLUED_LEADING = re.compile(r"\d[\d.]*[^\d.]")  # Oracle reads 1FROM as 1 FROM
_GLUED_DECIMAL = re.compile(r"\.\d+[^\d.]")  # and d.1FROM as d .1 FROM
_FOREIGN_SIGN = re.compile(r"""[^\w\s$#.:,()=<>!+*/|-]|--|/\*""", re.ASCII)  # quotes, ";", "@", comments and hints
_OWN_CONTAINER = re.compile(
    r"\b(?:WHERE|AND)\s+(?:\w+\.)?con_id = TO_NUMBER\(SYS_CONTEXT\('USERENV', 'CON_ID'\)\)", re.IGNORECASE
)


def _words(body: str) -> list[str]:
    return ["".join(word.split()).upper() for word in _WORD.findall(body)]


def _known_source(source: str, following: str) -> bool:
    return source in ALLOWED_OBJECTS or (source == "(" and following == "SELECT")


def _joins_by_comma(words: list[str]) -> bool:
    """Whether a FROM clause has a comma of its own, behind which a source would go unseen."""
    clauses = [""]  # the clause at each depth of parentheses
    for word in words:
        if word in _CLAUSES:
            clauses[-1] = word
        elif word == "(":
            clauses.append("")
        elif word == ")" and len(clauses) > 1:
            clauses.pop()
        elif word == "," and clauses[-1] == "FROM":
            return True
    return False


def _unknown_names(words: list[str]) -> bool:
    """Whether a dotted name is neither an allow-listed object nor a column of one: it can be a call of a package."""
    aliases = {alias for source, alias in zip(words, words[1:], strict=False) if source in ALLOWED_OBJECTS}
    dotted = [word for word in words if "." in word[1:] and not word[0].isdigit()]
    return any(word not in ALLOWED_OBJECTS and word.rpartition(".")[0] not in aliases for word in dotted)


def _has_glued_number(word: str) -> bool:
    return _GLUED_LEADING.match(word) is not None or _GLUED_DECIMAL.search(word) is not None


def _reads_other_containers(sql: str, words: list[str]) -> bool:
    """Whether a ``V_$CON_*`` view lacks its own condition on ``con_id``, or the statement has a word that can undo one.
    An ``AND`` in the ``ON`` of an outer join passes, although it filters nothing."""
    views = sum(word.startswith("SYS.V_$CON_") for word in words)
    return views > 0 and (len(_OWN_CONTAINER.findall(sql)) < views or "OR" in words or "NOT" in words)


@functools.lru_cache(maxsize=256)
def violations(sql: str) -> tuple[str, ...]:
    """The rules a statement breaks, by name and without its text; none for a statement that may be sent."""
    body = _LITERAL.sub(" 0 ", sql.removeprefix(MARKER))
    words = _words(body)
    sources = zip(words, words[1:], [*words[2:], ""], strict=False)
    broken = {
        "marker": not sql.startswith(_START),
        "row cap": not sql.endswith(_CAP),
        "licence or privacy": _FORBIDDEN.search(sql) is not None,
        "sign": _FOREIGN_SIGN.search(body) is not None,
        "number": any(_has_glued_number(word) for word in words),
        "source": any(word in _BEFORE_A_SOURCE and not _known_source(*after) for word, *after in sources),
        "comma join": _joins_by_comma(words),
        "name": _unknown_names(words),
        "call": any(
            after == "(" and word[0].isalnum() and word not in _BEFORE_A_PARENTHESIS
            for word, after in zip(words, words[1:], strict=False)
        ),
        "own container": _reads_other_containers(sql, words),
    }
    return tuple(rule for rule, is_broken in broken.items() if is_broken)
