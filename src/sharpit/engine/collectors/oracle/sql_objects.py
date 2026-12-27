"""The statements of the waits, tables, indexes and storage, as BootUI's ``OracleSql`` has them."""

WAIT_EVENTS_CONTAINER = (
    "/* sharpit:oracle */ SELECT wait_class, event,"
    " total_waits_fg AS total_waits,"
    " total_timeouts_fg AS total_timeouts,"
    " time_waited_micro_fg AS time_waited_micro"
    " FROM SYS.V_$CON_SYSTEM_EVENT"
    " WHERE con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID'))"
    " AND UPPER(wait_class) <> 'IDLE'"
    " AND total_waits_fg > 0"
    " ORDER BY time_waited_micro_fg DESC, event"
    " FETCH FIRST :cap ROWS ONLY"
)

WAIT_EVENTS_INSTANCE = (
    "/* sharpit:oracle */ SELECT wait_class, event,"
    " total_waits_fg AS total_waits,"
    " total_timeouts_fg AS total_timeouts,"
    " time_waited_micro_fg AS time_waited_micro"
    " FROM SYS.V_$SYSTEM_EVENT"
    " WHERE UPPER(wait_class) <> 'IDLE'"
    " AND total_waits_fg > 0"
    " ORDER BY time_waited_micro_fg DESC, event"
    " FETCH FIRST :cap ROWS ONLY"
)

TABLES_CATALOG = (
    "/* sharpit:oracle */ SELECT t.owner AS schema_name, t.table_name, t.iot_type, t.temporary, t.partitioned,"
    " t.num_rows, t.blocks,"
    " TO_CHAR(t.last_analyzed, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS last_analyzed_iso,"
    " m.inserts, m.updates, m.deletes, m.truncated"
    " FROM SYS.ALL_TABLES t"
    " LEFT JOIN SYS.ALL_TAB_MODIFICATIONS m"
    " ON m.table_owner = t.owner"
    " AND m.table_name = t.table_name"
    " AND m.partition_name IS NULL"
    " AND m.subpartition_name IS NULL"
    " WHERE t.owner = :schema"
    " AND t.table_name NOT LIKE 'BIN$%'"
    " ORDER BY NVL(t.blocks, -1) DESC, NVL(t.num_rows, -1) DESC, t.table_name"
    " FETCH FIRST :cap ROWS ONLY"
)

SCHEMA_LOBS = (
    "/* sharpit:oracle */ SELECT table_name, segment_name, index_name"
    " FROM SYS.ALL_LOBS"
    " WHERE owner = :schema"
    " AND table_name NOT LIKE 'BIN$%'"
    " FETCH FIRST :cap ROWS ONLY"
)

USER_SEGMENT_SIZES = (
    "/* sharpit:oracle */ SELECT segment_name, segment_type, SUM(bytes) AS total_bytes"
    " FROM SYS.USER_SEGMENTS"
    " WHERE segment_name NOT LIKE 'BIN$%'"
    " GROUP BY segment_name, segment_type"
    " FETCH FIRST :cap ROWS ONLY"
)

DBA_SEGMENT_SIZES = (
    "/* sharpit:oracle */ SELECT segment_name, segment_type, SUM(bytes) AS total_bytes"
    " FROM SYS.DBA_SEGMENTS"
    " WHERE owner = :schema"
    " AND segment_name NOT LIKE 'BIN$%'"
    " GROUP BY segment_name, segment_type"
    " FETCH FIRST :cap ROWS ONLY"
)

SEGMENT_STATISTICS = (
    "/* sharpit:oracle */ SELECT object_name, object_type, statistic_name, SUM(value) AS stat_value"
    " FROM SYS.V_$SEGMENT_STATISTICS"
    " WHERE owner = :schema"
    " AND statistic_name IN ('logical reads', 'physical reads', 'row lock waits')"
    " AND object_name NOT LIKE 'BIN$%'"
    " GROUP BY object_name, object_type, statistic_name"
    " FETCH FIRST :cap ROWS ONLY"
)

INDEXES_CATALOG = (
    "/* sharpit:oracle */ SELECT owner AS schema_name, table_name, index_name, index_type, uniqueness,"
    " status, visibility, partitioned, orphaned_entries,"
    " blevel, leaf_blocks, distinct_keys, clustering_factor,"
    " TO_CHAR(last_analyzed, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS last_analyzed_iso"
    " FROM SYS.ALL_INDEXES"
    " WHERE table_owner = :schema"
    " AND table_name NOT LIKE 'BIN$%'"
    " AND index_name NOT LIKE 'BIN$%'"
    " ORDER BY NVL(leaf_blocks, -1) DESC, table_name, index_name"
    " FETCH FIRST :cap ROWS ONLY"
)

UNUSABLE_INDEX_PARTITIONS = (
    "/* sharpit:oracle */ SELECT index_name, SUM(unusable_count) AS unusable_partitions"
    " FROM ("
    "SELECT i.index_name, COUNT(*) AS unusable_count"
    " FROM SYS.ALL_IND_PARTITIONS p"
    " JOIN SYS.ALL_INDEXES i ON i.owner = p.index_owner AND i.index_name = p.index_name"
    " WHERE i.table_owner = :schema AND p.status = 'UNUSABLE' AND i.index_type <> 'DOMAIN'"
    " GROUP BY i.index_name"
    " UNION ALL "
    "SELECT i.index_name, COUNT(*) AS unusable_count"
    " FROM SYS.ALL_IND_SUBPARTITIONS sp"
    " JOIN SYS.ALL_INDEXES i ON i.owner = sp.index_owner AND i.index_name = sp.index_name"
    " WHERE i.table_owner = :schema AND sp.status = 'UNUSABLE' AND i.index_type <> 'DOMAIN'"
    " GROUP BY i.index_name"
    ")"
    " GROUP BY index_name"
    " FETCH FIRST :cap ROWS ONLY"
)

FOREIGN_KEY_COLUMNS = (
    "/* sharpit:oracle */ SELECT c.table_name, c.constraint_name, cc.column_name, cc.position"
    " FROM SYS.ALL_CONSTRAINTS c"
    " JOIN SYS.ALL_CONS_COLUMNS cc ON cc.owner = c.owner AND cc.constraint_name = c.constraint_name"
    " WHERE c.owner = :schema"
    " AND c.constraint_type = 'R'"
    " AND c.table_name NOT LIKE 'BIN$%'"
    " ORDER BY c.table_name, c.constraint_name, cc.position"
    " FETCH FIRST :cap ROWS ONLY"
)

INDEX_LEADING_COLUMNS = (
    "/* sharpit:oracle */ SELECT table_name, index_name, column_name, column_position"
    " FROM SYS.ALL_IND_COLUMNS"
    " WHERE table_owner = :schema"
    " AND table_name NOT LIKE 'BIN$%'"
    " ORDER BY table_name, index_name, column_position"
    " FETCH FIRST :cap ROWS ONLY"
)

DBA_INDEX_USAGE_BY_OWNER = (
    "/* sharpit:oracle */ SELECT name AS index_name, total_access_count, total_exec_count, total_rows_returned,"
    " TO_CHAR(last_used, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS last_used_iso"
    " FROM SYS.DBA_INDEX_USAGE"
    " WHERE owner = :schema"
    " FETCH FIRST :cap ROWS ONLY"
)

INDEX_USAGE_INFO = (
    "/* sharpit:oracle */ SELECT index_stats_enabled, index_stats_collection_type,"
    " TO_CHAR(last_flush_time, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS last_flush_iso"
    " FROM SYS.V_$INDEX_USAGE_INFO"
    " FETCH FIRST :cap ROWS ONLY"
)

DBA_TABLESPACES_METRICS = (
    "/* sharpit:oracle */ SELECT t.tablespace_name, t.contents, t.status, t.block_size,"
    " m.used_space AS used_blocks, m.tablespace_size AS max_blocks, m.used_percent"
    " FROM SYS.DBA_TABLESPACES t"
    " LEFT JOIN SYS.DBA_TABLESPACE_USAGE_METRICS m ON m.tablespace_name = t.tablespace_name"
    " ORDER BY NVL(m.used_percent, -1) DESC, t.tablespace_name"
    " FETCH FIRST :cap ROWS ONLY"
)

DBA_DATA_FILES_ROLLUP = (
    "/* sharpit:oracle */ SELECT tablespace_name, SUM(bytes) AS allocated_bytes,"
    " SUM(CASE WHEN autoextensible = 'YES' THEN GREATEST(bytes, maxbytes) ELSE bytes END) AS max_bytes,"
    " MAX(CASE WHEN autoextensible = 'YES' THEN 1 ELSE 0 END) AS any_autoextensible"
    " FROM SYS.DBA_DATA_FILES"
    " GROUP BY tablespace_name"
    " FETCH FIRST :cap ROWS ONLY"
)

DBA_TEMP_SPACE = (
    "/* sharpit:oracle */ SELECT tablespace_name, tablespace_size AS allocated_bytes, allocated_space, free_space"
    " FROM SYS.DBA_TEMP_FREE_SPACE"
    " FETCH FIRST :cap ROWS ONLY"
)

USER_TABLESPACES_QUOTAS = (
    "/* sharpit:oracle */ SELECT t.tablespace_name, t.contents, t.status, t.block_size,"
    " q.bytes AS quota_used_bytes, q.max_bytes AS quota_max_bytes"
    " FROM SYS.USER_TABLESPACES t"
    " LEFT JOIN SYS.USER_TS_QUOTAS q ON q.tablespace_name = t.tablespace_name"
    " ORDER BY t.tablespace_name"
    " FETCH FIRST :cap ROWS ONLY"
)

USER_SEGMENTS_BY_TABLESPACE = (
    "/* sharpit:oracle */ SELECT tablespace_name, SUM(bytes) AS used_bytes"
    " FROM SYS.USER_SEGMENTS"
    " WHERE segment_name NOT LIKE 'BIN$%'"
    " GROUP BY tablespace_name"
    " FETCH FIRST :cap ROWS ONLY"
)

SESSION_UNLIMITED_TS_PRIV = (
    "/* sharpit:oracle */ SELECT privilege"
    " FROM SYS.SESSION_PRIVS"
    " WHERE privilege = 'UNLIMITED TABLESPACE'"
    " FETCH FIRST :cap ROWS ONLY"
)

UNDO_INTERVALS = (
    "/* sharpit:oracle */ SELECT TO_CHAR(begin_time, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS begin_time_iso,"
    " TO_CHAR(end_time, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS end_time_iso,"
    " undoblks, txncount, maxquerylen, maxqueryid,"
    " ssolderrcnt, nospaceerrcnt, tuned_undoretention"
    " FROM SYS.V_$UNDOSTAT"
    " WHERE (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " ORDER BY begin_time DESC"
    " FETCH FIRST :cap ROWS ONLY"
)
