"""The tablespaces and undo intervals of the ``oracle`` panel, or the quotas of the login where it may not read them."""

from __future__ import annotations

from sharpit.engine.collectors.oracle import sql_objects as sql
from sharpit.engine.collectors.oracle.common import CONTAINER, SCHEMA_QUOTA, SESSION, Outcome, State, grant_hint
from sharpit.engine.collectors.oracle.dto import Tablespace
from sharpit.engine.collectors.oracle.queries import Row
from sharpit.engine.collectors.oracle.values import counter, integer, multiply_exact, number, ratio

_METRICS = "SYS.DBA_TABLESPACE_USAGE_METRICS"
_TABLESPACES = "SYS.DBA_TABLESPACES"
_DATA_FILES = "SYS.DBA_DATA_FILES"
_TEMP_SPACE = "SYS.DBA_TEMP_FREE_SPACE"
_UNDO = "SYS.V_$UNDOSTAT"
_INTERVALS = 6  # an hour


def collect(state: State) -> None:
    if state.is_lost("storage"):
        return
    section, cap = state.sections["storage"], state.limits.max_tablespaces
    outcome = state.query("storage", _METRICS, sql.DBA_TABLESPACES_METRICS, {}, cap, CONTAINER)
    if outcome.rows is not None:
        files = _by_tablespace(state, _DATA_FILES, sql.DBA_DATA_FILES_ROLLUP, CONTAINER)
        temporary = _by_tablespace(state, _TEMP_SPACE, sql.DBA_TEMP_SPACE, CONTAINER)
        for row in outcome.rows.values:
            name = row["tablespace_name"]
            state.tablespaces.append(_tablespace(state, row, files.get(name), temporary.get(name)))
    elif state.lost:
        state.give_up("storage", outcome)
        return
    elif state.owns_schema:
        _instead(state, outcome)
    else:
        section.skipped, section.failed = outcome.denied, not outcome.denied
        why = f"{_METRICS} is inaccessible, and" if outcome.denied else outcome.reason
        section.reason(
            f"{why} SESSION_USER differs from CURRENT_SCHEMA so USER_TS_QUOTAS / USER_SEGMENTS were skipped rather "
            "than report another user's storage."
        )
        if outcome.denied:
            section.suggest(grant_hint(_METRICS, _TABLESPACES, _UNDO))
    if not state.lost:
        _undo(state)


def _instead(state: State, outcome: Outcome) -> None:
    """Read the quotas of the login, because ``outcome`` is that the tablespaces were not read."""
    section = state.sections["storage"]
    if outcome.denied:
        section.suggest(grant_hint(_METRICS, _TABLESPACES, _DATA_FILES, _TEMP_SPACE, _UNDO))
    if _quotas(state):
        section.scope = SCHEMA_QUOTA
        why = f"Container-wide {_METRICS} is inaccessible; showing" if outcome.denied else f"{outcome.reason} Showing"
        section.reasons.insert(0, f"{why} schema tablespace quotas and segment bytes for SESSION_USER.")
    elif outcome.reason and outcome.reason not in section.reasons:
        section.reasons.insert(0, outcome.reason)


def _by_tablespace(state: State, source: str, statement: str, scope: str) -> dict[str, Row]:
    rows = state.rows("storage", source, statement, {}, state.limits.max_tablespaces, scope)
    # a null name, of which the driver could decode a part only, is no key
    return {row["tablespace_name"]: row for row in rows.values if row["tablespace_name"] is not None} if rows else {}


def _tablespace(state: State, row: Row, files: Row | None, temporary: Row | None) -> Tablespace:
    size = row["block_size"]
    grows = counter(files["any_autoextensible"]) if files else None
    return {
        "tablespaceName": state.text(row["tablespace_name"]),
        "contents": state.text(row["contents"]),
        "scope": CONTAINER,
        "status": state.text(row["status"]),
        "blockSizeBytes": counter(size),
        "usedBytes": multiply_exact(row["used_blocks"], size),
        "allocatedBytes": counter((files or temporary or {}).get("allocated_bytes")),
        "maxBytes": multiply_exact(row["max_blocks"], size),
        "usedPercentOfMax": number(row["used_percent"]),
        "quotaMaxBytes": None,
        "unlimitedQuota": None,  # quotas belong to users: this view has none
        "autoextensible": None if grows is None else grows == "1",
    }


def _quotas(state: State) -> bool:
    privilege = state.rows("storage", "SYS.SESSION_PRIVS", sql.SESSION_UNLIMITED_TS_PRIV, {}, 1, SESSION)
    everywhere = None if privilege is None or privilege.reason else bool(privilege.values)
    segments = _by_tablespace(state, "SYS.USER_SEGMENTS", sql.USER_SEGMENTS_BY_TABLESPACE, SCHEMA_QUOTA)
    source, cap = "SYS.USER_TABLESPACES", state.limits.max_tablespaces
    outcome = state.query("storage", source, sql.USER_TABLESPACES_QUOTAS, {}, cap, SCHEMA_QUOTA)
    if outcome.rows is None:
        state.give_up("storage", outcome)
        return False
    for row in outcome.rows.values:
        # -1 is Oracle's sign for a quota without a limit
        unlimited = True if str(row["quota_max_bytes"]).strip() in ("-1", "-1.0") else everywhere
        quota = None if unlimited else counter(row["quota_max_bytes"])
        used = counter(row["quota_used_bytes"]) or counter(segments.get(row["tablespace_name"], {}).get("used_bytes"))
        state.tablespaces.append(
            {
                "tablespaceName": state.text(row["tablespace_name"]),
                "contents": state.text(row["contents"]),
                "scope": SCHEMA_QUOTA,
                "status": state.text(row["status"]),
                "blockSizeBytes": counter(row["block_size"]),
                "usedBytes": used,
                "allocatedBytes": None,
                "maxBytes": quota,
                "usedPercentOfMax": ratio(multiply_exact(used, 100), quota, 2) if unlimited is False else None,
                "quotaMaxBytes": quota,
                "unlimitedQuota": unlimited,
                "autoextensible": None,
            }
        )
    return True


def _undo(state: State) -> None:
    section = state.sections["storage"]
    truncated = section.truncated
    outcome = state.query("storage", _UNDO, sql.UNDO_INTERVALS, {}, _INTERVALS, CONTAINER)
    if outcome.rows is None:
        if not outcome.denied:
            section.reason(outcome.reason)
        elif not section.skipped:
            section.reason(f"{_UNDO} is inaccessible; 10-minute undo & ORA-01555 intervals are unavailable.")
        return
    section.truncated = truncated  # the server keeps days of intervals: the last ones are all that is asked for
    if outcome.rows.values:
        section.skipped = section.failed = False
    for row in outcome.rows.values:
        state.undo_intervals.append(
            {
                "beginTime": state.text(row["begin_time_iso"]),
                "endTime": state.text(row["end_time_iso"]),
                "undoBlocks": counter(row["undoblks"]),
                "txCount": counter(row["txncount"]),
                "maxQuerySeconds": integer(row["maxquerylen"]),
                "maxQuerySqlId": state.text(row["maxqueryid"]),
                "snapshotTooOldCount": counter(row["ssolderrcnt"]),
                "noSpaceErrorCount": counter(row["nospaceerrcnt"]),
                "tunedUndoRetentionSeconds": integer(row["tuned_undoretention"]),
            }
        )
