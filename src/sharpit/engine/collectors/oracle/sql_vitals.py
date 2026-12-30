"""The statements of the settings and the vital signs, as BootUI's ``OracleSql`` has them."""

INSTANCE_INFO = (
    "/* sharpit:oracle */ SELECT instance_number, instance_name, version,"
    " TO_CHAR(startup_time, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS startup_time_iso,"
    " status, parallel, database_status, edition"
    " FROM SYS.V_$INSTANCE"
    " FETCH FIRST :cap ROWS ONLY"
)

CONTAINER_INFO = (
    "/* sharpit:oracle */ SELECT con_id, name, open_mode, restricted,"
    " TO_CHAR(open_time, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS open_time_iso, total_size"
    " FROM SYS.V_$CONTAINERS"
    " WHERE con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID'))"
    " FETCH FIRST :cap ROWS ONLY"
)

RESOURCE_LIMITS = (
    "/* sharpit:oracle */ SELECT resource_name, current_utilization, max_utilization,"
    " initial_allocation, limit_value, con_id"
    " FROM SYS.V_$RESOURCE_LIMIT"
    " WHERE resource_name IN ('processes', 'sessions')"
    " AND (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " ORDER BY resource_name, con_id ASC"
    " FETCH FIRST :cap ROWS ONLY"
)

TIME_MODEL_CONTAINER = (
    "/* sharpit:oracle */ SELECT stat_name, value"
    " FROM SYS.V_$CON_SYS_TIME_MODEL"
    " WHERE con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID'))"
    " AND stat_name IN ("
    "'DB time', 'DB CPU', 'sql execute elapsed time', 'parse time elapsed',"
    " 'hard parse elapsed time', 'PL/SQL execution elapsed time',"
    " 'connection management call elapsed time', 'failed parse elapsed time'"
    ")"
    " ORDER BY value DESC, stat_name"
    " FETCH FIRST :cap ROWS ONLY"
)

TIME_MODEL_INSTANCE = (
    "/* sharpit:oracle */ SELECT stat_name, value"
    " FROM SYS.V_$SYS_TIME_MODEL"
    " WHERE stat_name IN ("
    "'DB time', 'DB CPU', 'sql execute elapsed time', 'parse time elapsed',"
    " 'hard parse elapsed time', 'PL/SQL execution elapsed time',"
    " 'connection management call elapsed time', 'failed parse elapsed time'"
    ")"
    " ORDER BY value DESC, stat_name"
    " FETCH FIRST :cap ROWS ONLY"
)

SYSSTAT_CONTAINER = (
    "/* sharpit:oracle */ SELECT name, value"
    " FROM SYS.V_$CON_SYSSTAT"
    " WHERE con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID'))"
    " AND name IN ("
    "'session logical reads', 'physical reads', 'db block changes', 'consistent gets',"
    " 'db block gets', 'parse count (total)', 'parse count (hard)', 'parse count (failures)',"
    " 'execute count', 'session cursor cache hits', 'user commits', 'user rollbacks',"
    " 'redo size', 'sorts (memory)', 'sorts (disk)', 'logons cumulative',"
    " 'enqueue waits', 'enqueue timeouts', 'enqueue deadlocks'"
    ")"
    " ORDER BY name"
    " FETCH FIRST :cap ROWS ONLY"
)

SYSSTAT_INSTANCE = (
    "/* sharpit:oracle */ SELECT name, value"
    " FROM SYS.V_$SYSSTAT"
    " WHERE name IN ("
    "'session logical reads', 'physical reads', 'db block changes', 'consistent gets',"
    " 'db block gets', 'parse count (total)', 'parse count (hard)', 'parse count (failures)',"
    " 'execute count', 'session cursor cache hits', 'user commits', 'user rollbacks',"
    " 'redo size', 'sorts (memory)', 'sorts (disk)', 'logons cumulative',"
    " 'enqueue waits', 'enqueue timeouts', 'enqueue deadlocks'"
    ")"
    " ORDER BY name"
    " FETCH FIRST :cap ROWS ONLY"
)

SGA_INFO = (
    "/* sharpit:oracle */ SELECT name, bytes, resizeable, con_id"
    " FROM SYS.V_$SGAINFO"
    " WHERE name IN ("
    "'Buffer Cache Size', 'Shared Pool Size', 'Large Pool Size',"
    " 'Java Pool Size', 'Free SGA Memory Available', 'Maximum SGA Size'"
    ")"
    " AND (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " ORDER BY name, con_id ASC"
    " FETCH FIRST :cap ROWS ONLY"
)

PGA_STAT = (
    "/* sharpit:oracle */ SELECT name, value, unit, con_id"
    " FROM SYS.V_$PGASTAT"
    " WHERE name IN ("
    "'aggregate PGA target parameter', 'aggregate PGA auto target', 'total PGA inuse',"
    " 'total PGA allocated', 'maximum PGA allocated', 'over allocation count', 'cache hit percentage'"
    ")"
    " AND (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " ORDER BY name, con_id ASC"
    " FETCH FIRST :cap ROWS ONLY"
)

SCHEMA_INVALID_OBJECTS = (
    "/* sharpit:oracle */ SELECT COUNT(*) AS invalid_count"
    " FROM SYS.ALL_OBJECTS"
    " WHERE owner = :schema"
    " AND status = 'INVALID'"
    " AND object_name NOT LIKE 'BIN$%'"
    " FETCH FIRST :cap ROWS ONLY"
)

PARAMETERS = (
    "/* sharpit:oracle */ SELECT name, value, isdefault, ismodified, ispdb_modifiable"
    " FROM SYS.V_$PARAMETER"
    " WHERE name IN ("
    "'processes', 'sessions', 'open_cursors', 'session_cached_cursors', 'cursor_sharing',"
    " 'sga_target', 'sga_max_size', 'memory_target', 'pga_aggregate_target', 'pga_aggregate_limit',"
    " 'db_block_size', 'undo_tablespace', 'undo_retention', 'statistics_level', 'timed_statistics',"
    " 'control_management_pack_access', 'commit_write', 'commit_logging', 'commit_wait',"
    " 'ddl_lock_timeout', 'max_idle_time', 'max_idle_blocker_time', 'optimizer_mode',"
    " 'optimizer_index_cost_adj', 'optimizer_use_invisible_indexes', 'parallel_max_servers',"
    " 'resource_limit', 'time_at_dbtimezone', 'fixed_date', 'sysdate_at_dbtimezone'"
    ")"
    " ORDER BY name"
    " FETCH FIRST :cap ROWS ONLY"
)

NLS_PARAMETERS = (
    "/* sharpit:oracle */ SELECT s.parameter AS name, s.value AS session_value, d.value AS database_value"
    " FROM SYS.NLS_SESSION_PARAMETERS s"
    " LEFT JOIN SYS.NLS_DATABASE_PARAMETERS d ON d.parameter = s.parameter"
    " WHERE s.parameter IN ("
    "'NLS_COMP', 'NLS_SORT', 'NLS_CHARACTERSET', 'NLS_NCHAR_CHARACTERSET',"
    " 'NLS_LENGTH_SEMANTICS', 'NLS_DATE_FORMAT', 'NLS_TIMESTAMP_FORMAT', 'NLS_TIMESTAMP_TZ_FORMAT'"
    ")"
    " ORDER BY s.parameter"
    " FETCH FIRST :cap ROWS ONLY"
)
