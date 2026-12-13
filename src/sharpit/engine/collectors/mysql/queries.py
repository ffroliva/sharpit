"""The catalog SQL the ``mysql`` panel runs (BootUI 2.2.0 contract §6)."""

from __future__ import annotations

CAPABILITIES_SQL = (
    "SELECT @@version AS version, @@version_comment AS version_comment, @@performance_schema AS performance_schema, "
    "@@lower_case_table_names AS lower_case_table_names"
)

CONSUMERS_SQL = """
SELECT NAME AS name, ENABLED AS enabled
FROM performance_schema.setup_consumers
WHERE NAME IN ('statements_digest', 'global_instrumentation', 'thread_instrumentation')
ORDER BY NAME LIMIT 3
"""

INSTRUMENTS_SQL = """
SELECT CASE WHEN NAME LIKE 'statement/sql/%%' THEN 'statement'
            WHEN NAME='wait/io/table/sql/handler' THEN 'table'
            ELSE 'metadata-lock' END AS category,
       COUNT(*) AS instruments,
       SUM(ENABLED='YES') AS enabled,
       SUM(TIMED='YES' AND ENABLED='YES') AS timed
FROM performance_schema.setup_instruments
WHERE NAME LIKE 'statement/sql/%%'
   OR NAME IN ('wait/io/table/sql/handler', 'wait/lock/metadata/sql/mdl')
GROUP BY category ORDER BY category LIMIT 3
"""

OBJECT_RULES_SQL = """
SELECT OBJECT_SCHEMA AS schema_name, OBJECT_NAME AS object_name,
       ENABLED AS enabled, TIMED AS timed
FROM performance_schema.setup_objects
WHERE OBJECT_TYPE='TABLE'
  AND (OBJECT_SCHEMA=%s OR (OBJECT_SCHEMA='%%' AND OBJECT_NAME='%%'))
ORDER BY OBJECT_SCHEMA, OBJECT_NAME LIMIT 1025
"""

MAX_OBJECT_RULES = 1024

INDEX_USAGE_SQL = """
SELECT OBJECT_SCHEMA AS table_schema,
       OBJECT_NAME AS table_name,
       INDEX_NAME AS index_name,
       COUNT_READ AS read_ops,
       COUNT_WRITE AS write_ops,
       COUNT_FETCH AS fetches,
       COUNT_INSERT AS inserts,
       COUNT_UPDATE AS updates,
       COUNT_DELETE AS deletes,
       SUM_TIMER_WAIT AS time
FROM performance_schema.table_io_waits_summary_by_index_usage
WHERE OBJECT_SCHEMA=%s
ORDER BY OBJECT_NAME, INDEX_NAME
LIMIT %s
"""

DATABASE_SQL = "SELECT DATABASE() AS current_database, CONNECTION_ID() AS connection_id LIMIT 1"

STATUS_SQL = """
SELECT VARIABLE_NAME AS name, VARIABLE_VALUE AS value
FROM performance_schema.global_status
WHERE VARIABLE_NAME IN (
    'Uptime','Threads_connected','Threads_running','Max_used_connections','Connections','Aborted_connects',
    'Innodb_buffer_pool_reads','Innodb_buffer_pool_read_requests','Innodb_buffer_pool_pages_total',
    'Innodb_buffer_pool_pages_data','Innodb_buffer_pool_pages_dirty','Innodb_buffer_pool_pages_free',
    'Innodb_buffer_pool_wait_free','Innodb_row_lock_current_waits','Innodb_row_lock_waits',
    'Innodb_row_lock_time','Innodb_log_waits'
)
ORDER BY VARIABLE_NAME LIMIT 17
"""

STATUS_SHOW_SQL = """
SHOW GLOBAL STATUS WHERE Variable_name IN (
    'Uptime','Threads_connected','Threads_running','Max_used_connections','Connections','Aborted_connects',
    'Innodb_buffer_pool_reads','Innodb_buffer_pool_read_requests','Innodb_buffer_pool_pages_total',
    'Innodb_buffer_pool_pages_data','Innodb_buffer_pool_pages_dirty','Innodb_buffer_pool_pages_free',
    'Innodb_buffer_pool_wait_free','Innodb_row_lock_current_waits','Innodb_row_lock_waits',
    'Innodb_row_lock_time','Innodb_log_waits'
)
"""

INNODB_METRICS_SQL = """
SELECT NAME AS name, COUNT AS value, STATUS AS status
FROM information_schema.innodb_metrics
WHERE NAME IN ('lock_deadlocks','trx_rseg_history_len')
ORDER BY NAME LIMIT 2
"""

INNODB_METRICS_MARIADB_SQL = """
SELECT NAME AS name, COUNT AS value, ENABLED AS status
FROM information_schema.innodb_metrics
WHERE NAME IN ('lock_deadlocks','trx_rseg_history_len')
ORDER BY NAME LIMIT 2
"""

SERVER_ID_SQL = "SELECT @@server_uuid AS server_id LIMIT 1"

SETTINGS_SQL = "SHOW GLOBAL VARIABLES"

CURATED_SETTINGS: tuple[str, ...] = (
    "autocommit",
    "binlog_format",
    "character_set_server",
    "collation_server",
    "connect_timeout",
    "default_authentication_plugin",
    "innodb_buffer_pool_instances",
    "innodb_buffer_pool_size",
    "innodb_flush_log_at_trx_commit",
    "innodb_lock_wait_timeout",
    "innodb_log_file_size",
    "interactive_timeout",
    "lock_wait_timeout",
    "log_queries_not_using_indexes",
    "long_query_time",
    "max_connections",
    "max_execution_time",
    "max_heap_table_size",
    "read_only",
    "slow_query_log",
    "sql_mode",
    "super_read_only",
    "sync_binlog",
    "table_open_cache",
    "thread_cache_size",
    "tmp_table_size",
    "transaction_isolation",
    "version",
    "version_comment",
    "version_compile_os",
    "wait_timeout",
)

SESSIONS_SQL = """
SELECT THREAD_ID AS thread_id,
       PROCESSLIST_ID AS connection_id,
       PROCESSLIST_USER AS user,
       PROCESSLIST_HOST AS host,
       PROCESSLIST_DB AS db,
       PROCESSLIST_COMMAND AS command,
       PROCESSLIST_STATE AS state,
       PROCESSLIST_TIME AS state_seconds
FROM performance_schema.threads
WHERE TYPE='FOREGROUND' AND PROCESSLIST_DB=%s AND PROCESSLIST_ID<>%s
ORDER BY (PROCESSLIST_COMMAND='Sleep'), PROCESSLIST_TIME DESC, THREAD_ID
LIMIT %s
"""

TRANSACTIONS_SQL = """
SELECT TRX_MYSQL_THREAD_ID AS connection_id,
       TRX_STATE AS state,
       TIMESTAMPDIFF(SECOND, TRX_STARTED, NOW()) AS age_seconds,
       TRX_ROWS_LOCKED AS rows_locked,
       TRX_ROWS_MODIFIED AS rows_modified
FROM information_schema.innodb_trx
WHERE FIND_IN_SET(CAST(TRX_MYSQL_THREAD_ID AS CHAR), %s)>0
ORDER BY TRX_MYSQL_THREAD_ID
LIMIT %s
"""

STATEMENTS_TIMED_SQL = """
SELECT DIGEST AS digest,
       SCHEMA_NAME AS schema_name,
       LEFT(DIGEST_TEXT, 400) AS digest_text,
       COUNT_STAR AS calls,
       SUM_TIMER_WAIT AS total_time,
       AVG_TIMER_WAIT AS average_time,
       MAX_TIMER_WAIT AS max_time,
       SUM_ROWS_EXAMINED AS rows_examined,
       SUM_ROWS_SENT AS rows_sent,
       SUM_ERRORS AS errors,
       SUM_CREATED_TMP_TABLES AS temporary_tables,
       SUM_CREATED_TMP_DISK_TABLES AS temporary_disk_tables
FROM performance_schema.events_statements_summary_by_digest
WHERE SCHEMA_NAME=%s AND DIGEST IS NOT NULL
ORDER BY SUM_TIMER_WAIT DESC, DIGEST
LIMIT %s
"""

STATEMENTS_COUNT_SQL = """
SELECT DIGEST AS digest,
       SCHEMA_NAME AS schema_name,
       LEFT(DIGEST_TEXT, 400) AS digest_text,
       COUNT_STAR AS calls,
       SUM_TIMER_WAIT AS total_time,
       AVG_TIMER_WAIT AS average_time,
       MAX_TIMER_WAIT AS max_time,
       SUM_ROWS_EXAMINED AS rows_examined,
       SUM_ROWS_SENT AS rows_sent,
       SUM_ERRORS AS errors,
       SUM_CREATED_TMP_TABLES AS temporary_tables,
       SUM_CREATED_TMP_DISK_TABLES AS temporary_disk_tables
FROM performance_schema.events_statements_summary_by_digest
WHERE SCHEMA_NAME=%s AND DIGEST IS NOT NULL
ORDER BY COUNT_STAR DESC, DIGEST
LIMIT %s
"""

DIGEST_OVERFLOW_SQL = """
SELECT COUNT_STAR AS calls
FROM performance_schema.events_statements_summary_by_digest
WHERE SCHEMA_NAME IS NULL AND DIGEST IS NULL
LIMIT 1
"""

INDEXES_SQL = """
SELECT TABLE_SCHEMA AS table_schema,
       TABLE_NAME AS table_name,
       INDEX_NAME AS index_name,
       NON_UNIQUE AS non_unique,
       SEQ_IN_INDEX AS seq_in_index,
       COLUMN_NAME AS column_name,
       CARDINALITY AS cardinality,
       INDEX_TYPE AS index_type
FROM information_schema.STATISTICS
WHERE TABLE_SCHEMA NOT IN ('information_schema', 'performance_schema', 'mysql', 'sys')
ORDER BY TABLE_SCHEMA, TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX
"""

TABLES_EXACT_SQL = """
SELECT TABLE_SCHEMA AS table_schema,
       TABLE_NAME AS table_name,
       CONVERT(TABLE_NAME USING utf8mb4) COLLATE utf8mb4_bin AS instrumentation_name,
       TABLE_TYPE AS table_type,
       ENGINE AS engine,
       TABLE_ROWS AS table_rows,
       AVG_ROW_LENGTH AS avg_row_length,
       DATA_LENGTH AS data_length,
       INDEX_LENGTH AS index_length,
       DATA_FREE AS data_free
FROM information_schema.TABLES
WHERE TABLE_SCHEMA=%s AND CONVERT(TABLE_SCHEMA USING utf8mb4) COLLATE utf8mb4_bin=%s
  AND TABLE_TYPE='BASE TABLE'
ORDER BY TABLE_NAME
LIMIT %s
"""

TABLES_FOLDED_SQL = TABLES_EXACT_SQL.replace(
    "CONVERT(TABLE_NAME USING utf8mb4) COLLATE utf8mb4_bin",
    "LOWER(CONVERT(TABLE_NAME USING utf8mb4) COLLATE utf8mb4_bin)",
).replace(
    "CONVERT(TABLE_SCHEMA USING utf8mb4) COLLATE utf8mb4_bin",
    "LOWER(CONVERT(TABLE_SCHEMA USING utf8mb4) COLLATE utf8mb4_bin)",
)

TABLE_IO_EXACT_SQL = """
SELECT OBJECT_SCHEMA AS object_schema,
       OBJECT_NAME AS table_name,
       CONVERT(OBJECT_NAME USING utf8mb4) COLLATE utf8mb4_bin AS instrumentation_name,
       COUNT_READ AS read_ops,
       COUNT_WRITE AS write_ops,
       SUM_TIMER_WAIT AS time
FROM performance_schema.table_io_waits_summary_by_table
WHERE OBJECT_SCHEMA=%s
ORDER BY OBJECT_NAME
LIMIT %s
"""

TABLE_IO_FOLDED_SQL = TABLE_IO_EXACT_SQL.replace(
    "CONVERT(OBJECT_NAME USING utf8mb4) COLLATE utf8mb4_bin",
    "LOWER(CONVERT(OBJECT_NAME USING utf8mb4) COLLATE utf8mb4_bin)",
)

ROW_LOCK_WAITS_SQL = """
SELECT e.REQUESTING_THREAD_ID AS requesting_thread, e.BLOCKING_THREAD_ID AS blocking_thread,
       e.OBJECT_SCHEMA AS schema_name, e.OBJECT_NAME AS object_name, e.INDEX_NAME AS index_name,
       e.LOCK_MODE AS requested_mode, b.LOCK_MODE AS blocking_mode
FROM (
    SELECT w.ENGINE, w.REQUESTING_THREAD_ID, w.BLOCKING_THREAD_ID,
           w.BLOCKING_ENGINE_LOCK_ID, w.REQUESTING_ENGINE_LOCK_ID,
           r.OBJECT_SCHEMA, r.OBJECT_NAME, r.INDEX_NAME, r.LOCK_MODE
    FROM performance_schema.data_lock_waits w
    JOIN performance_schema.data_locks r
      ON r.ENGINE=w.ENGINE AND r.ENGINE_LOCK_ID=w.REQUESTING_ENGINE_LOCK_ID
    WHERE r.OBJECT_SCHEMA=%s
    ORDER BY w.REQUESTING_THREAD_ID,w.BLOCKING_THREAD_ID,w.REQUESTING_ENGINE_LOCK_ID
    LIMIT %s
) e
LEFT JOIN performance_schema.data_locks b
  ON b.ENGINE=e.ENGINE AND b.ENGINE_LOCK_ID=e.BLOCKING_ENGINE_LOCK_ID
ORDER BY e.REQUESTING_THREAD_ID,e.BLOCKING_THREAD_ID,e.REQUESTING_ENGINE_LOCK_ID
LIMIT %s
"""

ROW_LOCK_WAITS_MARIADB_SQL = """
SELECT rt.THREAD_ID AS requesting_thread, bt.THREAD_ID AS blocking_thread,
       r.LOCK_TABLE AS lock_table, r.LOCK_INDEX AS index_name, r.LOCK_MODE AS requested_mode,
       b.LOCK_MODE AS blocking_mode
FROM information_schema.innodb_lock_waits w
JOIN information_schema.innodb_locks r ON r.LOCK_ID=w.REQUESTED_LOCK_ID
LEFT JOIN information_schema.innodb_locks b ON b.LOCK_ID=w.BLOCKING_LOCK_ID
LEFT JOIN information_schema.innodb_trx rx ON rx.TRX_ID=w.REQUESTING_TRX_ID
LEFT JOIN information_schema.innodb_trx bx ON bx.TRX_ID=w.BLOCKING_TRX_ID
LEFT JOIN performance_schema.threads rt ON rt.PROCESSLIST_ID=rx.TRX_MYSQL_THREAD_ID
LEFT JOIN performance_schema.threads bt ON bt.PROCESSLIST_ID=bx.TRX_MYSQL_THREAD_ID
WHERE LEFT(LOWER(CONVERT(r.LOCK_TABLE USING utf8mb4) COLLATE utf8mb4_bin),%s)=LOWER(%s)
ORDER BY rt.THREAD_ID,bt.THREAD_ID,w.REQUESTED_LOCK_ID
LIMIT %s
"""

ROW_LOCK_WAITS_MARIADB_EXACT_SQL = ROW_LOCK_WAITS_MARIADB_SQL.replace(
    "LEFT(LOWER(CONVERT(r.LOCK_TABLE USING utf8mb4) COLLATE utf8mb4_bin),%s)=LOWER(%s)",
    "LEFT(CONVERT(r.LOCK_TABLE USING utf8mb4) COLLATE utf8mb4_bin,%s)=%s",
)

METADATA_LOCKS_SQL = """
SELECT OWNER_THREAD_ID AS requesting_thread, OBJECT_SCHEMA AS schema_name,
       OBJECT_NAME AS object_name, LOCK_TYPE AS requested_mode
FROM performance_schema.metadata_locks
WHERE OBJECT_SCHEMA=%s AND LOCK_STATUS='PENDING'
ORDER BY OWNER_THREAD_ID,OBJECT_NAME,LOCK_TYPE
LIMIT %s
"""

REPLICATION_RECEIVER_SQL = """
SELECT CHANNEL_NAME AS channel, SERVICE_STATE AS state, SOURCE_UUID AS source_uuid,
       LAST_ERROR_NUMBER AS error, LAST_ERROR_MESSAGE AS last_error_message,
       LAST_ERROR_TIMESTAMP AS last_error_timestamp
FROM performance_schema.replication_connection_status
ORDER BY CHANNEL_NAME LIMIT %s
"""

REPLICATION_APPLIER_SQL = """
SELECT CHANNEL_NAME AS channel, SERVICE_STATE AS state
FROM performance_schema.replication_applier_status
ORDER BY CHANNEL_NAME LIMIT %s
"""

REPLICATION_COORDINATOR_SQL = """
SELECT CHANNEL_NAME AS channel, LAST_ERROR_NUMBER AS error
FROM performance_schema.replication_applier_status_by_coordinator
ORDER BY CHANNEL_NAME LIMIT %s
"""

REPLICATION_WORKER_SQL = """
SELECT CHANNEL_NAME AS channel, COUNT(*) AS workers, SUM(LAST_ERROR_NUMBER<>0) AS errors,
       MAX(LAST_ERROR_NUMBER) AS error
FROM performance_schema.replication_applier_status_by_worker
GROUP BY CHANNEL_NAME ORDER BY CHANNEL_NAME LIMIT %s
"""
