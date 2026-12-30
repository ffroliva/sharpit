"""Which server and session answer: Oracle Database 19c or later, or no read."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from sharpit.engine.collectors.oracle import queries
from sharpit.engine.collectors.oracle.queries import Row
from sharpit.engine.collectors.oracle.values import text
from sharpit.engine.dbread import ReadBudget
from sharpit.engine.masking import Masker
from sharpit.engine.sqla.readonly import ORACLE_LOST, ORACLE_TIMED_OUT, oracle_code

BEFORE_19C = "Oracle Database before 19c is not supported by the Oracle panel; this datasource was skipped."
NOT_ORACLE = (
    "This datasource did not confirm a genuine Oracle Database 19c+ server (Oracle compatibility modes and non-Oracle "
    "servers are skipped)."
)
NO_SESSION = "Required Oracle metadata was not reported; no safety or identity value was inferred."
_MIN_MAJOR = 19
# ``(?<![\d.])`` prevents re-entry into digit runs (measured linear up to 512 KB).
_VERSION = re.compile(r"(?<![\d.])(\d+)(?:\.\d+){1,4}", re.ASCII)  # NOSONAR - removing lookbehind widens and slows
_METADATA = "datasource metadata"


class IdentityError(LookupError):
    """The server's version or session could not be read; ``reason`` is safe to show."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Server:
    """``refused`` says why the server is not read; the version and the session are then not to be used."""

    refused: str | None = None
    version: str | None = None
    banner: str | None = None
    context: Row = field(default_factory=lambda: {})


def is_genuine(banner: str | None) -> bool:
    """Oracle names itself before the word "database"; a server in a compatibility mode names Oracle after it."""
    lower = (banner or "").lower()
    return 0 <= lower.find("oracle") < lower.find("database")


def identify(conn: Any, budget: ReadBudget, masker: Masker) -> Server:
    """Ask the server for its version, and a supported one for its session.

    These statements go out before there is a report with sections, so an error is raised, not noted: a lost connection
    or a timeout as the driver's error, the end of the time budget as ``TimeoutError``, no session or a text that the
    driver could not decode as ``IdentityError``.
    """
    banner, version = _from_banner(conn, budget, masker) or _from_component(conn, budget, masker) or (None, None)
    if banner is None:
        return Server(NOT_ORACLE)
    found = _VERSION.search(version or banner)
    if found is None:
        return Server(NOT_ORACLE, banner=banner)
    version = version or found[0]
    if int(found[1]) < _MIN_MAJOR:
        return Server(BEFORE_19C, version, banner)
    rows = _read(conn, budget, queries.SESSION_CONTEXT, 1)
    if len(rows.values) != 1 or rows.truncated:
        raise IdentityError(NO_SESSION)
    return Server(None, version, banner, rows.values[0])


def _read(conn: Any, budget: ReadBudget, sql: str, cap: int) -> queries.Rows:
    if budget.exhausted():
        raise TimeoutError(queries.out_of_time(_METADATA))
    rows = queries.read(conn, sql, {}, cap, budget)
    if rows.reason:
        if queries.UNDECODED in rows.reason or queries.DECODED_IN_PART in rows.reason:
            raise IdentityError(rows.reason)
        raise TimeoutError(queries.out_of_time(_METADATA))
    return rows


def _rows_or_code(conn: Any, budget: ReadBudget, sql: str) -> list[Row] | int | str:
    """The rows, or the code with which the server refused this one statement."""
    try:
        return _read(conn, budget, sql, 5).values
    except Exception as exc:
        code = oracle_code(exc)
        if not code or conn.invalidated or code in ORACLE_LOST | ORACLE_TIMED_OUT:
            raise
        return code


def _from_banner(conn: Any, budget: ReadBudget, masker: Masker) -> tuple[str, str | None] | None:
    rows = _rows_or_code(conn, budget, queries.VERSION_V_DOLLAR)
    for row in rows if isinstance(rows, list) else ():
        banner = text(row["banner"], masker)
        if banner is not None and is_genuine(banner):
            return banner, None
    return None


def _from_component(conn: Any, budget: ReadBudget, masker: Masker) -> tuple[str, str | None] | None:
    rows = _rows_or_code(conn, budget, queries.VERSION_PRODUCT_COMPONENT)
    if not isinstance(rows, list) and rows in queries.UNSUPPORTED:
        rows = _rows_or_code(conn, budget, queries.VERSION_PRODUCT_COMPONENT_LEGACY)
    for row in rows if isinstance(rows, list) else ():
        product = text(row["product"], masker)
        if product is not None and is_genuine(product):
            version = text(row.get("version_full"), masker) or text(row["version"], masker)
            return (f"{product} {version}" if version else product), version
    return None
