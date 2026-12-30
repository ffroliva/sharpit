"""The indexes and tables. ``ANSWERS`` starts from the rows of BootUI's ``FakeOracleServer``.
The other rows are constructed for one rule each; no server answered here."""

from __future__ import annotations

from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, budget, oracle_error, state

from sharpit.engine.collectors.oracle import objects
from sharpit.engine.collectors.oracle import sql_objects as sql
from sharpit.engine.collectors.oracle.common import State, data_source
from sharpit.engine.collectors.oracle.limits import RowLimits
from sharpit.engine.masking import Exposure, Masker

DENIED = oracle_error("ORA-00942")
TIMEOUT = oracle_error("DPY-4024")
INDEX = (
    "SCHEMA_NAME",
    "TABLE_NAME",
    "INDEX_NAME",
    "INDEX_TYPE",
    "UNIQUENESS",
    "STATUS",
    "VISIBILITY",
    "PARTITIONED",
    "ORPHANED_ENTRIES",
    "BLEVEL",
    "LEAF_BLOCKS",
    "DISTINCT_KEYS",
    "CLUSTERING_FACTOR",
    "LAST_ANALYZED_ISO",
)
TABLE = (
    "SCHEMA_NAME",
    "TABLE_NAME",
    "IOT_TYPE",
    "TEMPORARY",
    "PARTITIONED",
    "NUM_ROWS",
    "BLOCKS",
    "LAST_ANALYZED_ISO",
    "INSERTS",
    "UPDATES",
    "DELETES",
    "TRUNCATED",
)
PARTS = ("INDEX_NAME", "UNUSABLE_PARTITIONS")
KEYS = ("TABLE_NAME", "CONSTRAINT_NAME", "COLUMN_NAME", "POSITION")
COLUMNS = ("TABLE_NAME", "INDEX_NAME", "COLUMN_NAME", "COLUMN_POSITION")
USAGE = ("INDEX_NAME", "TOTAL_ACCESS_COUNT", "TOTAL_EXEC_COUNT", "TOTAL_ROWS_RETURNED", "LAST_USED_ISO")
USAGE_INFO = ("INDEX_STATS_ENABLED", "INDEX_STATS_COLLECTION_TYPE", "LAST_FLUSH_ISO")
LOBS = ("TABLE_NAME", "SEGMENT_NAME", "INDEX_NAME")
SIZES = ("SEGMENT_NAME", "SEGMENT_TYPE", "TOTAL_BYTES")
STATISTICS = ("OBJECT_NAME", "OBJECT_TYPE", "STATISTIC_NAME", "STAT_VALUE")
SPLIT = {"current_schema": "APP_OWNER", "session_user": "APP_RUNTIME", "con_id": "3"}


def _index(name: str = "IX_ORDERS_CUSTOMER", **changes: Any) -> tuple[Any, ...]:
    row = ("APP", "ORDERS", name, "NORMAL", "NONUNIQUE", "VALID", "VISIBLE", "NO", "NO", 1, 24, 500, 120, None)
    return tuple(changes.get(column.lower(), value) for column, value in zip(INDEX, row, strict=True))


def _table(name: str = "ORDERS", **changes: Any) -> tuple[Any, ...]:
    row = ("APP", name, None, "N", "NO", 1000, 64, "2026-12-10T07:05:00", 15, 3, 0, "NO")
    return tuple(changes.get(column.lower(), value) for column, value in zip(TABLE, row, strict=True))


SEGMENTS = [("ORDERS", "TABLE", 524288), ("IX_ORDERS_CUSTOMER", "INDEX", 131072)]
ANSWERS: dict[str, Any] = {
    sql.INDEXES_CATALOG: (INDEX, [_index()]),
    sql.UNUSABLE_INDEX_PARTITIONS: (PARTS, []),
    sql.FOREIGN_KEY_COLUMNS: (KEYS, [("ORDERS", "FK_ORDERS_CUSTOMER", "CUSTOMER_ID", 1)]),
    sql.INDEX_LEADING_COLUMNS: (COLUMNS, [("ORDERS", "IX_ORDERS_CUSTOMER", "CUSTOMER_ID", 1)]),
    sql.DBA_INDEX_USAGE_BY_OWNER: (USAGE, [("IX_ORDERS_CUSTOMER", 120, 80, 450, "2026-12-10T09:45:00")]),
    sql.INDEX_USAGE_INFO: (USAGE_INFO, [(1, 1, "2026-12-10T09:45:00")]),
    sql.TABLES_CATALOG: (TABLE, [_table()]),
    sql.SCHEMA_LOBS: (LOBS, []),
    sql.DBA_SEGMENT_SIZES: (SIZES, SEGMENTS),
    sql.USER_SEGMENT_SIZES: (SIZES, SEGMENTS),
    sql.SEGMENT_STATISTICS: (
        STATISTICS,
        [("ORDERS", "TABLE", "logical reads", 800), ("IX_ORDERS_CUSTOMER", "INDEX", "row lock waits", 0)],
    ),
}


def _collect(answers: dict[str, Any] | None = None, level: str = "TYPICAL", **options: Any) -> State:
    current = state(FakeOracleConnection(ANSWERS | (answers or {})), **options)
    current.statistics_level = level
    objects.collect(current)
    return current


def _section(current: State, key: str) -> dict[str, Any]:
    return next(dict(section) for section in data_source(current)["sections"] if section["id"] == key)


def _sent(current: State) -> list[str]:
    return [statement for statement, _binds in current.conn.sent]


def _unusable(current: State) -> str | None:
    return next(sign["value"] for sign in current.vital_signs if sign["id"] == "schema_unusable_indexes")


# ported: OracleInsightServiceTests.collectsPrivilegedSectionsComputesDeltasAndRedactsStatementLiterals
def test_an_index_with_everything_known() -> None:
    current = _collect()
    assert current.indexes == [
        {
            "schemaName": "APP",
            "tableName": "ORDERS",
            "indexName": "IX_ORDERS_CUSTOMER",
            "indexType": "NORMAL",
            "uniqueness": "NONUNIQUE",
            "status": "VALID",
            "visibility": "VISIBLE",
            "partitioned": False,
            "unusablePartitions": 0,
            "orphanedEntries": False,
            "supportsForeignKey": True,
            "blevel": 1,
            "leafBlocks": "24",
            "distinctKeys": "500",
            "clusteringFactor": "120",
            "segmentBytes": "131072",
            "totalAccessCount": "120",
            "totalExecCount": "80",
            "totalRowsReturned": "450",
            "lastUsed": "2026-12-10T09:45:00",
            "logicalReads": None,
            "rowLockWaits": "0",
        }
    ]
    assert _unusable(current) == "0"
    assert _section(current, "indexes")["reason"] is None
    assert _section(current, "indexes")["hint"] == (
        "Index usage counters come from SYS.DBA_INDEX_USAGE (SAMPLED collection, flushed periodically; last flush "
        "2026-12-10T09:45:00). Missing or zero access counts never prove an index is safe to drop."
    )


def test_a_table_with_everything_known() -> None:
    current = _collect()
    assert current.tables == [
        {
            "schemaName": "APP",
            "tableName": "ORDERS",
            "organization": "HEAP",
            "partitioned": False,
            "estimatedRows": "1000",
            "blocks": "64",
            "segmentBytes": "524288",
            "lobBytes": None,
            "lastAnalyzed": "2026-12-10T07:05:00",
            "insertsSinceAnalyze": "15",
            "updatesSinceAnalyze": "3",
            "deletesSinceAnalyze": "0",
            "truncatedSinceAnalyze": False,
            "logicalReads": "800",
            "physicalReads": None,
            "rowLockWaits": None,
        }
    ]
    assert _section(current, "tables")["reason"] is None


# ported: OracleInsightServiceTests.degradesGracefullyForTier1UserAndSkipsUserViewsWhenLoginDiffersFromCurrentSchema
def test_a_login_without_grants_keeps_the_catalog_of_another_schema() -> None:
    denied = {key: DENIED for key in ANSWERS if "SYS.V_$" in key or "SYS.DBA_" in key}
    current = _collect(denied, context=SPLIT)
    reason = (
        "Segment byte totals are unavailable because SESSION_USER differs from CURRENT_SCHEMA and SYS.DBA_SEGMENTS is "
        "inaccessible."
    )
    assert (_section(current, "indexes")["status"], _section(current, "tables")["status"]) == ("AVAILABLE", "AVAILABLE")
    assert (reason in _section(current, "indexes")["reason"], reason in _section(current, "tables")["reason"]) == (
        True,
        True,
    )
    assert (
        "SYS.DBA_INDEX_USAGE is inaccessible; showing Tier-1 catalog structure"
        in (_section(current, "indexes")["reason"])
    )
    assert "GRANT READ ON SYS.DBA_INDEX_USAGE, SYS.V_$INDEX_USAGE_INFO TO" in _section(current, "indexes")["hint"]
    assert "GRANT READ ON SYS.DBA_SEGMENTS TO" in _section(current, "tables")["hint"]
    assert not [statement for statement in _sent(current) if "SYS.USER_" in statement]
    assert (current.tables[0]["segmentBytes"], current.indexes[0]["totalAccessCount"]) == (None, None)


def test_the_owner_of_the_schema_reads_the_sizes_from_its_own_view() -> None:
    current = _collect({sql.DBA_SEGMENT_SIZES: DENIED})
    assert (current.tables[0]["segmentBytes"], current.indexes[0]["segmentBytes"]) == ("524288", "131072")
    assert (_section(current, "indexes")["reason"], _section(current, "tables")["reason"]) == (None, None)


def test_sizes_that_ran_out_of_time_are_named_in_both_sections() -> None:
    current = _collect({sql.DBA_SEGMENT_SIZES: TIMEOUT}, context=SPLIT)
    assert "while reading SYS.DBA_SEGMENTS" in _section(current, "indexes")["reason"]
    assert "while reading SYS.DBA_SEGMENTS" in _section(current, "tables")["reason"]


def _supports(keys: list[tuple[str, str]], columns: list[str], **options: Any) -> bool | None:
    answers = {
        sql.FOREIGN_KEY_COLUMNS: (KEYS, [("ORDERS", key, column, 1) for key, column in keys]),
        sql.INDEX_LEADING_COLUMNS: (COLUMNS, [("ORDERS", "IX_ORDERS_CUSTOMER", column, 1) for column in columns]),
    }
    return _collect(answers | options).indexes[0]["supportsForeignKey"]


@pytest.mark.parametrize(
    ("columns", "supports"),
    [
        (["A", "B"], True),
        (["B", "A"], True),
        (["B", "A", "C"], True),
        (["A"], False),
        (["A", "C", "B"], False),
        (["C", "A", "B"], False),
    ],
)
def test_the_leading_columns_of_an_index_support_a_foreign_key_in_any_order(columns: list[str], supports: bool) -> None:
    assert _supports([("FK", "A"), ("FK", "B")], columns) is supports


@pytest.mark.parametrize("statement", [sql.FOREIGN_KEY_COLUMNS, sql.INDEX_LEADING_COLUMNS])
def test_support_is_unknown_when_keys_or_columns_were_not_read(statement: str) -> None:
    current = _collect({statement: DENIED})
    assert current.indexes[0]["supportsForeignKey"] is None
    assert "is missing or inaccessible" in _section(current, "indexes")["reason"]


def test_support_is_unknown_when_the_foreign_keys_were_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(objects, "_FOREIGN_KEYS", 2)
    keys = [("FK1", "A"), ("FK2", "B"), ("FK2", "C")]
    assert _supports(keys, ["D"]) is None
    assert _supports(keys, ["A"]) is True
    assert _supports(keys, ["B"]) is None  # FK2 has a second column that was not read


def test_support_that_was_found_stays_when_the_index_columns_were_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(objects, "_INDEX_COLUMNS", 1)
    assert _supports([("FK", "A")], ["A", "B"]) is True
    assert _supports([("FK", "B")], ["A", "B"]) is None


@pytest.mark.parametrize(
    ("found", "status", "broken", "total"),
    [
        ((PARTS, [("IX_ORDERS_CUSTOMER", 2)]), "UNUSABLE_PARTITIONS", 2, "1"),
        ((PARTS, []), "PARTITIONED_VALID", 0, "0"),
        (DENIED, "N/A", None, None),
    ],
)
def test_the_partitions_tell_the_status_of_a_partitioned_index(
    found: Any, status: str, broken: int | None, total: str | None
) -> None:
    catalog = (INDEX, [_index(status="N/A", partitioned="YES")])
    current = _collect({sql.INDEXES_CATALOG: catalog, sql.UNUSABLE_INDEX_PARTITIONS: found})
    index = current.indexes[0]
    assert (index["status"], index["unusablePartitions"], _unusable(current)) == (status, broken, total)


@pytest.mark.parametrize("partitioned", ["NO", None])
def test_an_unpartitioned_index_with_na_status_stays_na(partitioned: str | None) -> None:
    catalog = (INDEX, [_index(status="N/A", partitioned=partitioned)])
    current = _collect({sql.INDEXES_CATALOG: catalog})
    assert current.indexes[0]["status"] == "N/A"


def test_the_partitions_of_a_domain_index_are_unknown() -> None:
    catalog = (
        INDEX,
        [_index("IX_DOM", status="N/A", partitioned="YES", index_type="DOMAIN"), _index("IX_BAD", status="UNUSABLE")],
    )
    current = _collect({sql.INDEXES_CATALOG: catalog})
    assert (current.indexes[0]["status"], current.indexes[0]["unusablePartitions"], _unusable(current)) == (
        "N/A",
        None,
        None,
    )


def test_an_unusable_index_is_counted() -> None:
    assert _unusable(_collect({sql.INDEXES_CATALOG: (INDEX, [_index("A"), _index("B", status="UNUSABLE")])})) == "1"


def test_a_flag_the_server_did_not_give_is_unknown() -> None:
    changes = {
        sql.INDEXES_CATALOG: (INDEX, [_index(orphaned_entries=None)]),
        sql.TABLES_CATALOG: (TABLE, [_table(inserts=None, truncated=None)]),
    }
    current = _collect(changes)
    assert current.indexes[0]["orphanedEntries"] is None
    assert (current.tables[0]["insertsSinceAnalyze"], current.tables[0]["truncatedSinceAnalyze"]) == (None, None)


def test_an_index_of_another_schema_does_not_get_the_numbers_of_a_namesake() -> None:
    index = _collect({sql.INDEXES_CATALOG: (INDEX, [_index(schema_name="OTHER")])}).indexes[0]
    assert (index["segmentBytes"], index["totalAccessCount"], index["rowLockWaits"]) == (None, None, None)


def test_cross_schema_index_emits_index_owner_as_schema_name() -> None:
    ctx = {"current_schema": "APP_SCHEMA", "session_user": "APP_SCHEMA", "con_id": "3"}
    current = _collect({sql.INDEXES_CATALOG: (INDEX, [_index(schema_name="OTHER_OWNER")])}, context=ctx)
    assert current.indexes[0]["schemaName"] == "OTHER_OWNER"


@pytest.mark.parametrize("error", [DENIED, TIMEOUT], ids=["denied", "timed-out"])
def test_readable_indexes_make_vital_signs_available_after_vitals_had_no_rows(error: Exception) -> None:
    from sharpit.engine.collectors.oracle import sql_vitals, vitals  # noqa: PLC0415

    denied_vitals = {
        sql_vitals.PARAMETERS: error,
        sql_vitals.NLS_PARAMETERS: error,
        sql_vitals.INSTANCE_INFO: error,
        sql_vitals.CONTAINER_INFO: error,
        sql_vitals.RESOURCE_LIMITS: error,
        sql_vitals.TIME_MODEL_CONTAINER: error,
        sql_vitals.SYSSTAT_CONTAINER: error,
        sql_vitals.SGA_INFO: error,
        sql_vitals.PGA_STAT: error,
        sql_vitals.SCHEMA_INVALID_OBJECTS: error,
    }
    current = state(FakeOracleConnection(denied_vitals | ANSWERS))
    vitals.collect(current)
    objects.collect(current)
    current.sections["vital-signs"].row_count = len(current.vital_signs) + len(current.time_model)
    section = _section(current, "vital-signs")
    assert section["status"] == "AVAILABLE"
    assert section["rowCount"] == 1
    assert len(current.vital_signs) == 1
    assert current.vital_signs[0]["id"] == "schema_unusable_indexes"


@pytest.mark.parametrize(
    ("changes", "organization"),
    [({"temporary": "Y"}, "TEMPORARY"), ({"iot_type": "IOT"}, "IOT"), ({}, "HEAP")],
)
def test_the_organization_of_a_table(changes: dict[str, str], organization: str) -> None:
    assert _collect({sql.TABLES_CATALOG: (TABLE, [_table(**changes)])}).tables[0]["organization"] == organization


def _lob_bytes(lobs: Any, *sizes: tuple[str, str, int], limit: int = 200) -> str | None:
    answers = {sql.SCHEMA_LOBS: lobs, sql.DBA_SEGMENT_SIZES: (SIZES, sizes)}
    return _collect(answers, limits=RowLimits(max_tables=limit)).tables[0]["lobBytes"]


def test_the_bytes_of_lobs_are_those_of_their_segments_and_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    lobs = (LOBS, [("ORDERS", "LOB1", "IL1"), ("ORDERS", "LOB2", "IL2"), ("OTHER", "LOB3", "IL3")])
    sizes = [
        ("LOB1", "LOBSEGMENT", 10),
        ("LOB2", "LOB PARTITION", 5),
        ("IL1", "LOBINDEX", 1),
        ("LOB3", "LOBSEGMENT", 7),
    ]
    assert _lob_bytes(lobs, *sizes) == "16"
    monkeypatch.setattr(objects, "_SEGMENTS", 3)
    assert _lob_bytes(lobs, *sizes) is None  # IL2 may be in a row that was cut


def test_lobs_that_were_cut_or_denied_leave_the_bytes_unknown() -> None:
    lobs = [("ORDERS", f"LOB{number}", None) for number in range(5)]
    sizes = [(f"LOB{number}", "LOBSEGMENT", 1) for number in range(5)]
    assert _lob_bytes((LOBS, lobs), *sizes) == "5"
    assert _lob_bytes((LOBS, lobs), *sizes, limit=1) is None
    assert _lob_bytes(DENIED, *sizes) is None


def test_the_index_of_a_lob_counts_as_an_index_and_for_the_lob() -> None:
    lobs = (LOBS, [("ORDERS", "LOB1", "IX_ORDERS_CUSTOMER")])
    assert _lob_bytes(lobs, ("IX_ORDERS_CUSTOMER", "INDEX PARTITION", 9)) == "9"


@pytest.mark.parametrize(
    ("level", "lock_waits", "reads"), [("TYPICAL", "0", "800"), ("UNKNOWN", None, "800"), ("BASIC", None, None)]
)
def test_segment_statistics_need_the_statistics_level(level: str, lock_waits: str | None, reads: str | None) -> None:
    current = _collect(level=level)
    assert (current.indexes[0]["rowLockWaits"], current.tables[0]["logicalReads"]) == (lock_waits, reads)
    assert (sql.SEGMENT_STATISTICS in _sent(current)) is (level != "BASIC")


def test_the_statistics_of_partitions_add_up() -> None:
    rows = [("ORDERS", "TABLE PARTITION", "Logical Reads", 2), ("ORDERS", "TABLE SUBPARTITION", "logical reads", 3)]
    assert _collect({sql.SEGMENT_STATISTICS: (STATISTICS, rows)}).tables[0]["logicalReads"] == "5"


def test_the_counts_of_a_usage_that_records_every_execution() -> None:
    current = _collect({sql.INDEX_USAGE_INFO: (USAGE_INFO, [(1, 0, None)])})
    assert "(ALL collection, flushed periodically). Missing" in _section(current, "indexes")["hint"]


def _many(indexes: int, tables: int) -> State:
    catalogs = {
        sql.INDEXES_CATALOG: (INDEX, [_index(f"IX{number}") for number in range(indexes)]),
        sql.TABLES_CATALOG: (TABLE, [_table(f"T{number}") for number in range(tables)]),
    }
    return _collect(catalogs)


def test_more_objects_than_the_limits_are_cut_without_a_statement_for_each_row() -> None:
    current = _many(501, 201)
    assert (len(current.indexes), len(current.tables)) == (500, 200)
    assert (_section(current, "indexes")["truncated"], _section(current, "tables")["truncated"]) == (True, True)
    assert _unusable(current) is None
    assert _sent(current) == [
        sql.INDEXES_CATALOG,
        sql.UNUSABLE_INDEX_PARTITIONS,
        sql.FOREIGN_KEY_COLUMNS,
        sql.INDEX_LEADING_COLUMNS,
        sql.DBA_INDEX_USAGE_BY_OWNER,
        sql.INDEX_USAGE_INFO,
        sql.DBA_SEGMENT_SIZES,
        sql.SEGMENT_STATISTICS,
        sql.TABLES_CATALOG,
        sql.SCHEMA_LOBS,
    ]


def test_as_many_objects_as_the_limits_are_not_cut() -> None:
    current = _many(500, 200)
    assert (_section(current, "indexes")["truncated"], _section(current, "tables")["truncated"]) == (False, False)
    assert _unusable(current) == "0"


@pytest.mark.parametrize(
    ("answers", "table_bytes", "index_bytes"),
    [
        ({sql.SEGMENT_STATISTICS: (STATISTICS, [("ORDERS", "TABLE", "logical reads", 800)])}, "524288", None),
        ({sql.DBA_SEGMENT_SIZES: (SIZES, [("ORDERS", "TABLE", 524288)])}, "524288", None),
    ],
    ids=["sizes", "statistics"],
)
def test_cut_segments_are_told_to_both_sections(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any], table_bytes: str | None, index_bytes: str | None
) -> None:
    monkeypatch.setattr(objects, "_SEGMENTS", 1)
    current = _collect(answers)
    assert (_section(current, "indexes")["truncated"], _section(current, "tables")["truncated"]) == (True, True)
    assert (current.tables[0]["segmentBytes"], current.indexes[0]["segmentBytes"]) == (table_bytes, index_bytes)


@pytest.mark.parametrize(
    ("statement", "failed_section", "kept_section"),
    [(sql.INDEXES_CATALOG, "indexes", "tables"), (sql.TABLES_CATALOG, "tables", "indexes")],
)
@pytest.mark.parametrize(("error", "status"), [(DENIED, "SKIPPED"), (TIMEOUT, "FAILED")])
def test_a_catalog_that_was_not_read_ends_its_section_only(
    statement: str, failed_section: str, kept_section: str, error: Exception, status: str
) -> None:
    current = _collect({statement: error})
    assert (_section(current, failed_section)["status"], _section(current, kept_section)["status"]) == (
        status,
        "AVAILABLE",
    )
    kept = current.tables[0] if kept_section == "tables" else current.indexes[0]
    assert kept["segmentBytes"] == ("524288" if kept_section == "tables" else "131072")


def test_a_session_without_a_schema_reads_no_catalog() -> None:
    current = _collect(context={"con_id": "3"})
    assert _sent(current) == []
    assert (_section(current, "indexes")["status"], _section(current, "tables")["status"]) == ("SKIPPED", "SKIPPED")
    assert _section(current, "indexes")["reason"] == "CURRENT_SCHEMA was not reported; index catalog was skipped."
    assert _section(current, "tables")["reason"] == "CURRENT_SCHEMA was not reported; table catalog was skipped."


def test_a_connection_lost_in_the_indexes_skips_the_tables() -> None:
    current = _collect({sql.INDEXES_CATALOG: oracle_error("ORA-03113")})
    assert _sent(current) == [sql.INDEXES_CATALOG]
    assert _section(current, "tables")["reason"] == "Not queried after connection failure."


def test_the_schema_is_hidden_as_in_the_data_source() -> None:
    hidden = {"exposure": Exposure.METADATA_ONLY, "masker": Masker(Exposure.METADATA_ONLY, True)}
    current = _collect(**hidden)
    assert data_source(current)["schemaName"] == "******"
    assert (current.indexes[0]["schemaName"], current.tables[0]["schemaName"]) == ("******", "******")


def test_a_secret_in_a_name_is_hidden() -> None:
    secret = "tiger" + "9" * 6
    current = _collect({sql.TABLES_CATALOG: (TABLE, [_table(f"scott/{secret}@db")])})
    assert current.tables[0]["tableName"] == "******@db"


def test_support_is_unknown_when_the_time_ended_in_the_index_columns() -> None:
    current = _collect(budget=budget(free_looks=6))  # the seventh look is that at the only index column
    assert current.indexes[0]["supportsForeignKey"] is None


def test_denied_usage_does_not_hide_denied_foreign_keys() -> None:
    reason = _section(_collect({sql.DBA_INDEX_USAGE_BY_OWNER: DENIED, sql.FOREIGN_KEY_COLUMNS: DENIED}), "indexes")
    assert "SYS.DBA_INDEX_USAGE is inaccessible" in reason["reason"]
    assert "Object SYS.ALL_CONSTRAINTS is missing or inaccessible" in reason["reason"]


def test_the_owner_without_any_size_is_not_told_that_the_users_differ() -> None:
    current = _collect({sql.DBA_SEGMENT_SIZES: DENIED, sql.USER_SEGMENT_SIZES: DENIED})
    assert _section(current, "tables")["reason"] == (
        "Object SYS.USER_SEGMENTS is missing or inaccessible to the connected account."
    )


def test_denied_segment_statistics_are_named_in_both_sections() -> None:
    current = _collect({sql.SEGMENT_STATISTICS: DENIED})
    denied = "Object SYS.V_$SEGMENT_STATISTICS is missing or inaccessible to the connected account."
    assert (_section(current, "indexes")["reason"], _section(current, "tables")["reason"]) == (denied, denied)


# ---- names that could not be decoded: null, and never what joins two objects -----------------------------------------

A, B = "IX_A\ufffd", "IX_B\ufffd"  # two objects; the driver put U+FFFD for the bytes it could not decode
MEASURED = (
    "unusablePartitions",
    "supportsForeignKey",
    "segmentBytes",
    "totalAccessCount",
    "totalExecCount",
    "totalRowsReturned",
    "lastUsed",
    "logicalReads",
    "rowLockWaits",
)


def test_indexes_without_a_readable_name_share_no_number() -> None:
    current = _collect(
        {
            sql.INDEXES_CATALOG: (INDEX, [_index(A, partitioned="YES"), _index(B, partitioned="YES")]),
            sql.UNUSABLE_INDEX_PARTITIONS: (PARTS, [(A, 1), (B, 2)]),
            sql.INDEX_LEADING_COLUMNS: (COLUMNS, [("ORDERS", A, "CUSTOMER_ID", 1), ("ORDERS", B, "OTHER", 1)]),
            sql.DBA_INDEX_USAGE_BY_OWNER: (USAGE, [(A, 1, 2, 3, "2026-12-10"), (B, 4, 5, 6, "2026-12-11")]),
            sql.DBA_SEGMENT_SIZES: (SIZES, [(A, "INDEX", 100), (B, "INDEX", 200)]),
            sql.SEGMENT_STATISTICS: (
                STATISTICS,
                [(name, "INDEX", kind, 7) for name in (A, B) for kind in ("logical reads", "row lock waits")],
            ),
        }
    )
    shown = [dict(index) for index in current.indexes]
    assert [index["indexName"] for index in shown] == [None, None]
    assert [{key: index[key] for key in MEASURED} for index in shown] == [dict.fromkeys(MEASURED)] * 2


def test_tables_without_a_readable_name_share_no_number() -> None:
    current = _collect(
        {
            sql.TABLES_CATALOG: (TABLE, [_table(A), _table(B)]),
            sql.SCHEMA_LOBS: (LOBS, [(A, "SYS_LOB1", None), (B, "SYS_LOB2", None)]),
            sql.DBA_SEGMENT_SIZES: (
                SIZES,
                [(A, "TABLE", 100), (B, "TABLE", 200), ("SYS_LOB1", "LOBSEGMENT", 1), ("SYS_LOB2", "LOBSEGMENT", 2)],
            ),
            sql.SEGMENT_STATISTICS: (
                STATISTICS,
                [
                    (name, "TABLE", kind, 7)
                    for name in (A, B)
                    for kind in ("logical reads", "physical reads", "row lock waits")
                ],
            ),
        }
    )
    measured = ("segmentBytes", "lobBytes", "logicalReads", "physicalReads", "rowLockWaits")
    shown = [dict(table) for table in current.tables]
    assert [{key: table[key] for key in measured} for table in shown] == [dict.fromkeys(measured)] * 2


@pytest.mark.parametrize(
    ("keys", "columns"),
    [
        ([("FK", "A"), ("FK", "C\ufffd")], ["A", "D\ufffd"]),  # two columns that are not the same
        ([("FK", "A"), ("FK", "C\ufffd")], ["A"]),  # the key has a second column
        ([("FK\ufffd", "A"), ("FL\ufffd", "B")], ["A", "B"]),  # two keys that are not one
        ([("FK", "A")], ["D\ufffd", "A"]),  # another column comes first
    ],
    ids=["two columns", "a column of the key", "two keys", "the first column of the index"],
)
def test_a_name_that_is_unknown_makes_no_index_support_a_key(keys: list[tuple[str, str]], columns: list[str]) -> None:
    last = ("FZ", "Z")  # the last key of an incomplete answer is left out in any case
    assert _supports([*keys, last], columns) is None
