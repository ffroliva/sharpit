"""How the ``oracle`` panel sends a statement, and its statements that ask for the server and the session.

The statements of a collector stand in its own ``sql_*.py``; no other module of the package holds SQL. Each one starts
with the marker, names dictionary and ``V_$`` views with ``SYS.``, so that no schema or synonym can shadow them, binds
every value, and ends with the row cap. ``safety.violations`` holds these rules; ``read`` sends nothing that breaks one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sharpit.engine.collectors.oracle.safety import violations
from sharpit.engine.dbread import ReadBudget
from sharpit.engine.sqla.readonly import ORACLE_LOST, ORACLE_TIMED_OUT, oracle_code

Row = dict[str, Any]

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
    " SYS_CONTEXT('USERENV', 'SID') AS sid"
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
UNDECODED = "The driver could not decode a text; completed rows are retained and remaining rows are unknown."
DECODED_IN_PART = "The driver could not decode a text in full; that value is unknown."
CONNECTION_LOST = "The Oracle connection became unusable; remaining sections were not queried."


@dataclass(frozen=True)
class Rows:
    """At most the asked number of rows, keyed by lower-case column; ``reason`` says why some, or a value, may be
    missing."""

    values: list[Row]
    truncated: bool = False
    reason: str | None = None


def _both(in_part: str | None, ended: str | None) -> str | None:
    return " ".join(reason for reason in (in_part, ended) if reason) or None


def read(conn: Any, sql: str, binds: Mapping[str, Any], cap: int, budget: ReadBudget) -> Rows:
    """Send one fixed statement for ``cap`` rows and one more, which only shows that there are more.

    A text of which the driver could decode a part only (U+FFFD) is null: the masker knows a secret only whole. A type
    of text that it still refuses to decode ends the rows; that error holds the text and goes no further than here."""
    if broken := violations(sql):
        raise ValueError(f"An Oracle statement was not sent, because it breaks these rules: {', '.join(broken)}.")
    rows: list[Row] = []
    in_part = None
    try:
        with conn.exec_driver_sql(sql, {**binds, "cap": cap + 1}) as result:
            keys = result.keys()
            columns = [str.lower(key) for key in keys]  # SQLAlchemy leaves SERIAL# and SIZE in upper case
            for values in result:
                spent = _MATERIALIZATION_BUDGET if budget.exhausted() else None
                if len(rows) == cap:
                    return Rows(rows, truncated=True, reason=_both(in_part, spent))
                if spent is not None:
                    return Rows(rows, reason=_both(in_part, spent))
                row = dict(zip(columns, values, strict=True))
                for column, value in row.items():
                    if isinstance(value, str) and "\ufffd" in value:
                        row[column], in_part = None, DECODED_IN_PART
                rows.append(row)
    except UnicodeError:  # from the statement itself when the asyncio adapter fetches
        return Rows(rows, reason=_both(in_part, UNDECODED))
    return Rows(rows, reason=in_part)


def out_of_time(source: str) -> str:
    return f"Time budget or statement timeout reached while reading {source}; missing rows are unknown."


def reason_of(exc: Exception, source: str) -> str:
    """Why ``source`` was not read, from the error's code alone: driver text can hold SQL, values and addresses."""
    code = oracle_code(exc)
    if code in ORACLE_TIMED_OUT:
        return out_of_time(source)
    if code in DENIED:
        return f"Object {source} is missing or inaccessible to the connected account."
    if code in UNSUPPORTED:
        return f"Object {source} does not expose a column required on this Oracle version."
    if code in ORACLE_LOST:
        return CONNECTION_LOST
    if code == _CHANGED:
        return f"Oracle could not read {source} in this read-only transaction (ORA-01466). Read again."
    return f"Could not read {source} on this server. Raw driver error text and SQL are withheld."
