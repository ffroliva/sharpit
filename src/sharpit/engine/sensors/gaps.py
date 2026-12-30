"""The ledger of a session: what was not compared with the values of the requests, as counts by reason.

Every sensor counts here what it skipped, cut, dropped, failed at, began late or missed while it was off. A count only
rises, and it outlives a detach, a wipe and a second client. The runtime gate passes only while the ledger is empty: a
name missing from ``REASONS`` blocks as the others do. What no session ever watches is no gap but a stated limit.

A name is one of sharpit's own words, never a value, a text or a path of the application.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping

UNNAMED = "unnamed"
_BESIDE = "driver used beside SQLAlchemy", "statements sent through it are not recorded, use SQLAlchemy"
# reason -> what was not compared, as BootUI's holder line says it where it has one, and what to do about it
REASONS: Mapping[str, tuple[str, str]] = {
    "valuesTooLong": ("values longer than 256 characters were not held", "send shorter ones"),
    "valuesOverCount": ("values past 32 in a request were not held", "send fewer"),
    "credentialsNotCompared": ("credential values were too long or too many to compare", "send fewer, shorter ones"),
    "tableFull": ("requests held nothing: 128 requests held values already", "run fewer at once"),
    "stopped": ("requests reached their matching budget: later sinks were not checked", "do less in one request"),
    "partial": ("texts were checked in their first 16 KB only", "use shorter ones"),
    "busy": ("checks were skipped while another check of the same request ran", "run them one after the other"),
    "pairsSkipped": (
        "query strings or parameters were not read: too long, too many, not decodable, or of a type that is not read",
        "send fewer or valid ones, and keep the scope and its path_params a plain dict and its query_string bytes",
    ),
    "expired": ("requests ran for over 60 seconds: their later sinks were not checked", "make them shorter"),
    "refusedHandoff": (
        "matches gave no row: not made by the request's own endpoint or its dependencies",
        "look at them by hand",
    ),
    "errors": ("checks failed with an internal error", "report it to sharpit"),
    "dropped": ("matches were dropped: the agent's ring was full", "run fewer requests"),
    "requestsNotSampled": (
        "requests that the request sampling did not select were not checked in full",
        "set SHARPIT_RUNTIME_JOURNAL_SAMPLING_ENABLED=false",
    ),
    "overflow": ("texts held more than 8 matches", "send a value that occurs less often"),
    "late": ("texts of work that ran after its response were not checked", "wait for the work before the answer"),
    "notReported": ("texts held the value of a credential parameter, which gives no row", "look at them by hand"),
    "lateImport": ("sinks were first watched during the request that imported them", "import them before any request"),
    "argumentsCut": ("commands were checked in their first 32 arguments only", "pass fewer"),
    "urlsCut": ("outbound URLs were checked in their first 8 KB only", "use shorter ones"),
    "unread": (
        "calls of a watched sink could not be read",
        "read the reason of the sensor security-sinks, and name a program in a command that only sets NAME=value",
    ),
    "sinksOff": (
        "sinks could not be watched",
        "read the reason of the sensor security-sinks, and use no audit hook that raises an error for a new one",
    ),
    "interrupted": ("times a sensor was off or the recording was cleared", "keep sensors and capture on throughout"),
    "sql-trace": ("SQL source is off: SQL Trace", "set SHARPIT_SQL_TRACE_ENABLED=true and switch its panel on"),
    "sqlalchemy": ("SQL source is not recorded: SQLAlchemy", "import 2.0 or later before any request, keep capture on"),
    "sqlite3": (
        "SQL source may have connections that are not recorded: sqlite3",
        "set SHARPIT_SQL_TRACE_SQLITE3_ENABLED=true, and install sharpit before a connection is opened,"
        " sqlite3.connect is imported by name, kept in an object or replaced, or gc.freeze() is called; use no"
        " connection factory that is a function or runs code when it is subclassed",
    ),
    "sqlalchemy-raw-connection": ("connections were taken out of SQLAlchemy", "use no raw_connection()"),
    **dict.fromkeys(
        ("aiosqlite", "asyncpg", "psycopg", "psycopg2", "pymysql", "MySQLdb", "oracledb", "pyodbc"), _BESIDE
    ),
    UNNAMED: ("comparisons were skipped for a reason this version does not know", "use one version of sharpit"),
}


class Gaps(Counter[str]):
    """``gaps[reason] += 1`` where something is not compared, and nothing at all where everything is.

    shortcut: two threads counting one reason at once may lose a count, never the reason; use a lock when a figure has
    to be exact.
    """

    running = 0  # the requests of the application that run now: a sink first watched while one does was watched late


def why(reason: str) -> tuple[str, str]:
    return REASONS.get(reason, REASONS[UNNAMED])
