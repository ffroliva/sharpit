"""The tablespaces, quotas and undo intervals. ``ANSWERS`` starts from the rows of BootUI's ``FakeOracleServer``.
The other rows are constructed for one rule each; no server answered here."""

from __future__ import annotations

from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, oracle_error, state

from sharpit.engine.collectors.oracle import sql_objects as sql
from sharpit.engine.collectors.oracle import storage
from sharpit.engine.collectors.oracle.common import State, data_source
from sharpit.engine.collectors.oracle.limits import RowLimits

DENIED = oracle_error("ORA-00942")
TIMEOUT = oracle_error("DPY-4024")
METRICS = ("TABLESPACE_NAME", "CONTENTS", "STATUS", "BLOCK_SIZE", "USED_BLOCKS", "MAX_BLOCKS", "USED_PERCENT")
FILES = ("TABLESPACE_NAME", "ALLOCATED_BYTES", "MAX_BYTES", "ANY_AUTOEXTENSIBLE")
TEMP = ("TABLESPACE_NAME", "ALLOCATED_BYTES", "ALLOCATED_SPACE", "FREE_SPACE")
QUOTA = ("TABLESPACE_NAME", "CONTENTS", "STATUS", "BLOCK_SIZE", "QUOTA_USED_BYTES", "QUOTA_MAX_BYTES")
UNDO = (
    "BEGIN_TIME_ISO",
    "END_TIME_ISO",
    "UNDOBLKS",
    "TXNCOUNT",
    "MAXQUERYLEN",
    "MAXQUERYID",
    "SSOLDERRCNT",
    "NOSPACEERRCNT",
    "TUNED_UNDORETENTION",
)
INTERVAL = ("2026-12-10T09:50:00", "2026-12-10T10:00:00", 20, 55, 3, "sql0000000001", 0, 0, 900)
ANSWERS: dict[str, Any] = {
    sql.DBA_TABLESPACES_METRICS: (
        METRICS,
        [("USERS", "PERMANENT", "ONLINE", 8192, 128, 10240, 1.25), ("TEMP", "TEMPORARY", "ONLINE", 8192, 0, 10, 0)],
    ),
    sql.DBA_DATA_FILES_ROLLUP: (FILES, [("USERS", 10485760, 83886080, 1)]),
    sql.DBA_TEMP_SPACE: (TEMP, [("TEMP", 81920, 81920, 81920)]),
    sql.USER_TABLESPACES_QUOTAS: (QUOTA, [("USERS", "PERMANENT", "ONLINE", 8192, 1, 3)]),
    sql.USER_SEGMENTS_BY_TABLESPACE: (("TABLESPACE_NAME", "USED_BYTES"), [("USERS", 77)]),
    sql.SESSION_UNLIMITED_TS_PRIV: (("PRIVILEGE",), []),
    sql.UNDO_INTERVALS: (UNDO, [INTERVAL]),
}
OWNER = {sql.DBA_TABLESPACES_METRICS: DENIED}
SPLIT = {"current_schema": "APP_OWNER", "session_user": "APP_RUNTIME", "con_id": "3"}


def _collect(answers: dict[str, Any] | None = None, **options: Any) -> State:
    current = state(FakeOracleConnection(ANSWERS | (answers or {})), **options)
    storage.collect(current)
    return current


def _section(current: State) -> dict[str, Any]:
    return next(dict(section) for section in data_source(current)["sections"] if section["id"] == "storage")


def _quota(*row: Any) -> dict[str, Any]:
    return OWNER | {sql.USER_TABLESPACES_QUOTAS: (QUOTA, [("USERS", "PERMANENT", "ONLINE", 8192, *row)])}


def test_the_tablespaces_of_the_container() -> None:
    current = _collect()
    assert current.tablespaces == [
        {
            "tablespaceName": "USERS",
            "contents": "PERMANENT",
            "scope": "CONTAINER",
            "status": "ONLINE",
            "blockSizeBytes": "8192",
            "usedBytes": "1048576",
            "allocatedBytes": "10485760",
            "maxBytes": "83886080",
            "usedPercentOfMax": 1.25,
            "quotaMaxBytes": None,
            "unlimitedQuota": None,
            "autoextensible": True,
        },
        {
            "tablespaceName": "TEMP",
            "contents": "TEMPORARY",
            "scope": "CONTAINER",
            "status": "ONLINE",
            "blockSizeBytes": "8192",
            "usedBytes": "0",
            "allocatedBytes": "81920",
            "maxBytes": "81920",
            "usedPercentOfMax": 0.0,
            "quotaMaxBytes": None,
            "unlimitedQuota": None,
            "autoextensible": None,
        },
    ]
    assert (_section(current)["status"], _section(current)["reason"]) == ("AVAILABLE", None)


def test_denied_data_files_leave_the_allocated_bytes_unknown_and_are_named() -> None:
    current = _collect({sql.DBA_DATA_FILES_ROLLUP: DENIED})
    assert (current.tablespaces[0]["allocatedBytes"], current.tablespaces[0]["autoextensible"]) == (None, None)
    assert "SYS.DBA_DATA_FILES is missing or inaccessible" in _section(current)["reason"]


def test_the_undo_intervals() -> None:
    assert _collect().undo_intervals == [
        {
            "beginTime": "2026-12-10T09:50:00",
            "endTime": "2026-12-10T10:00:00",
            "undoBlocks": "20",
            "txCount": "55",
            "maxQuerySeconds": 3,
            "maxQuerySqlId": "sql0000000001",
            "snapshotTooOldCount": "0",
            "noSpaceErrorCount": "0",
            "tunedUndoRetentionSeconds": 900,
        }
    ]


def test_older_undo_intervals_are_not_a_cut_of_the_report() -> None:
    current = _collect({sql.UNDO_INTERVALS: (UNDO, [INTERVAL] * 7)})
    assert (len(current.undo_intervals), _section(current)["truncated"]) == (6, False)


def test_undo_intervals_do_not_hide_that_tablespaces_were_cut() -> None:
    answers = {sql.UNDO_INTERVALS: (UNDO, [INTERVAL] * 7)}
    current = _collect(answers, limits=RowLimits(max_tablespaces=1))
    assert (len(current.tablespaces), _section(current)["truncated"]) == (1, True)


def test_a_denied_undo_view_skips_only_its_part() -> None:
    current = _collect({sql.UNDO_INTERVALS: DENIED})
    assert (_section(current)["status"], len(current.tablespaces)) == ("AVAILABLE", 2)
    assert _section(current)["reason"] == (
        "SYS.V_$UNDOSTAT is inaccessible; 10-minute undo & ORA-01555 intervals are unavailable."
    )


def test_the_owner_of_the_schema_sees_its_quota() -> None:
    current = _collect(OWNER)
    assert current.tablespaces == [
        {
            "tablespaceName": "USERS",
            "contents": "PERMANENT",
            "scope": "SCHEMA_QUOTA",
            "status": "ONLINE",
            "blockSizeBytes": "8192",
            "usedBytes": "1",
            "allocatedBytes": None,
            "maxBytes": "3",
            "usedPercentOfMax": 33.33,
            "quotaMaxBytes": "3",
            "unlimitedQuota": False,
            "autoextensible": None,
        }
    ]
    section = _section(current)
    assert (section["status"], section["scope"]) == ("AVAILABLE", "SCHEMA_QUOTA")
    assert section["reason"] == (
        "Container-wide SYS.DBA_TABLESPACE_USAGE_METRICS is inaccessible; showing schema tablespace quotas and "
        "segment bytes for SESSION_USER."
    )
    assert "GRANT READ ON SYS.DBA_TABLESPACE_USAGE_METRICS, SYS.DBA_TABLESPACES, SYS.DBA_DATA_FILES" in section["hint"]


@pytest.mark.parametrize("limit", [-1, "-1", -1.0])
def test_an_unlimited_quota_has_no_ratio(limit: object) -> None:
    shown = _collect(_quota(1, limit)).tablespaces[0]
    assert (shown["unlimitedQuota"], shown["quotaMaxBytes"], shown["usedPercentOfMax"]) == (True, None, None)


def test_the_privilege_for_every_tablespace_overrules_a_quota() -> None:
    granted = {sql.SESSION_UNLIMITED_TS_PRIV: (("PRIVILEGE",), [("UNLIMITED TABLESPACE",)])}
    shown = _collect(OWNER | granted).tablespaces[0]
    assert (shown["unlimitedQuota"], shown["quotaMaxBytes"], shown["usedPercentOfMax"]) == (True, None, None)


def test_a_privilege_that_was_not_read_leaves_the_limit_unknown() -> None:
    current = _collect(OWNER | {sql.SESSION_UNLIMITED_TS_PRIV: TIMEOUT})
    shown = current.tablespaces[0]
    assert (shown["unlimitedQuota"], shown["quotaMaxBytes"], shown["usedPercentOfMax"]) == (None, "3", None)
    assert "while reading SYS.SESSION_PRIVS" in _section(current)["reason"]


def test_without_a_quota_the_segments_tell_the_used_bytes() -> None:
    shown = _collect(_quota(None, None)).tablespaces[0]
    assert (shown["usedBytes"], shown["quotaMaxBytes"], shown["usedPercentOfMax"]) == ("77", None, None)


def test_a_quota_that_is_not_used_stays_zero() -> None:
    assert _collect(_quota(0, 3)).tablespaces[0]["usedBytes"] == "0"


# ported: OracleInsightServiceTests.degradesGracefullyForTier1UserAndSkipsUserViewsWhenLoginDiffersFromCurrentSchema
def test_the_storage_of_another_user_is_not_read() -> None:
    current = _collect(dict.fromkeys(ANSWERS, DENIED), context=SPLIT)
    section = _section(current)
    assert section["status"] == "SKIPPED"
    assert section["reason"] == (
        "SYS.DBA_TABLESPACE_USAGE_METRICS is inaccessible, and SESSION_USER differs from CURRENT_SCHEMA so "
        "USER_TS_QUOTAS / USER_SEGMENTS were skipped rather than report another user's storage."
    )
    assert "GRANT READ ON SYS.DBA_TABLESPACE_USAGE_METRICS, SYS.DBA_TABLESPACES, SYS.V_$UNDOSTAT" in section["hint"]
    assert [sent[0] for sent in current.conn.sent] == [sql.DBA_TABLESPACES_METRICS, sql.UNDO_INTERVALS]


@pytest.mark.parametrize("context", [SPLIT, SPLIT | {"session_user": "APP_OWNER"}])
def test_a_view_that_ran_out_of_time_is_not_called_inaccessible(context: dict[str, str]) -> None:
    section = _section(_collect({sql.DBA_TABLESPACES_METRICS: TIMEOUT}, context=context))
    assert section["reason"].startswith("Time budget or statement timeout reached while reading SYS.DBA_TABLESPACE")
    assert ("inaccessible" in section["reason"], section["hint"]) == (False, None)


def test_quotas_that_were_not_read_fail_the_section() -> None:
    section = _section(_collect(OWNER | {sql.USER_TABLESPACES_QUOTAS: TIMEOUT, sql.UNDO_INTERVALS: DENIED}))
    assert section["status"] == "FAILED"
    assert "while reading SYS.USER_TABLESPACES" in section["reason"]
    assert "showing" not in section["reason"].lower()


@pytest.mark.parametrize(
    ("answers", "context"),
    [
        ({sql.DBA_TABLESPACES_METRICS: DENIED}, SPLIT),
        ({sql.DBA_TABLESPACES_METRICS: TIMEOUT}, SPLIT),
        (OWNER | {sql.USER_TABLESPACES_QUOTAS: TIMEOUT}, None),
    ],
    ids=["denied-split", "timed-out-split", "failed-quotas"],
)
def test_readable_undo_makes_storage_available_when_tablespaces_failed_or_skipped(
    answers: dict[str, Any], context: dict[str, str] | None
) -> None:
    options = {} if context is None else {"context": context}
    current = _collect(answers, **options)
    current.sections["storage"].row_count = len(current.tablespaces) + len(current.undo_intervals)
    section = _section(current)
    assert section["status"] == "AVAILABLE"
    assert section["rowCount"] == 1
    assert len(current.undo_intervals) == 1
    assert section["reason"] is not None


def test_a_lost_connection_on_tablespaces_does_not_claim_a_quota_fallback() -> None:
    current = _collect({sql.DBA_TABLESPACES_METRICS: oracle_error("ORA-03113")})
    section = _section(current)
    assert section["status"] == "FAILED"
    assert current.tablespaces == []
    assert section["reason"] == "The Oracle connection became unusable; remaining sections were not queried."
    assert [sent[0] for sent in current.conn.sent] == [sql.DBA_TABLESPACES_METRICS]


def test_after_a_lost_connection_the_storage_is_skipped() -> None:
    current = state()
    current.lost = True
    storage.collect(current)
    assert (_section(current)["status"], current.conn.sent) == ("SKIPPED", [])
    assert _section(current)["reason"] == "Not queried after connection failure."


def test_a_denied_undo_view_does_not_hide_denied_data_files() -> None:
    reason = _section(_collect({sql.DBA_DATA_FILES_ROLLUP: DENIED, sql.UNDO_INTERVALS: DENIED}))["reason"]
    assert "SYS.DBA_DATA_FILES is missing or inaccessible" in reason
    assert "SYS.V_$UNDOSTAT is inaccessible" in reason


def test_an_undo_view_that_timed_out_adds_its_reason_beside_earlier_ones() -> None:
    reason = _section(_collect({sql.DBA_DATA_FILES_ROLLUP: DENIED, sql.UNDO_INTERVALS: TIMEOUT}))["reason"]
    assert "SYS.DBA_DATA_FILES is missing or inaccessible" in reason
    assert "Time budget or statement timeout reached while reading SYS.V_$UNDOSTAT" in reason
    assert "SYS.V_$UNDOSTAT is inaccessible" not in reason


A, B = "TS_A\ufffd", "TS_B\ufffd"  # two tablespaces; the driver put U+FFFD for the bytes it could not decode


def test_tablespaces_without_a_readable_name_share_no_number() -> None:
    current = _collect(
        {
            sql.DBA_TABLESPACES_METRICS: (
                METRICS,
                [(name, "PERMANENT", "ONLINE", 8192, 128, 10240, 1.25) for name in (A, B)],
            ),
            sql.DBA_DATA_FILES_ROLLUP: (FILES, [(A, 100, 100, 1), (B, 200, 200, 0)]),
            sql.DBA_TEMP_SPACE: (TEMP, [(A, 300, 0, 0), (B, 400, 0, 0)]),
        }
    )
    shown = [
        (space["tablespaceName"], space["allocatedBytes"], space["autoextensible"]) for space in current.tablespaces
    ]
    assert shown == [(None, None, None)] * 2


def test_quotas_without_a_readable_name_share_no_number() -> None:
    rows = [(name, "PERMANENT", "ONLINE", 8192, None, 1000) for name in (A, B)]
    current = _collect(
        OWNER
        | {
            sql.USER_TABLESPACES_QUOTAS: (QUOTA, rows),
            sql.USER_SEGMENTS_BY_TABLESPACE: (("TABLESPACE_NAME", "USED_BYTES"), [(A, 77), (B, 88)]),
        }
    )
    assert [(space["tablespaceName"], space["usedBytes"]) for space in current.tablespaces] == [(None, None)] * 2
