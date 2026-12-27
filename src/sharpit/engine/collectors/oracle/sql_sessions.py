"""The statements of the sessions, locks and SQL statements, as BootUI's ``OracleSql`` has them."""

SESSIONS = (
    "/* sharpit:oracle */ SELECT sid, serial#, username, schemaname, status, state, wait_class, event,"
    " wait_time_micro, last_call_et, sql_id, taddr,"
    " module, action, client_identifier, program, machine, service_name,"
    " blocking_session_status, blocking_instance, blocking_session,"
    " final_blocking_instance, final_blocking_session, row_wait_obj#"
    " FROM SYS.V_$SESSION"
    " WHERE type = 'USER'"
    " AND (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " ORDER BY DECODE(status, 'ACTIVE', 0, 1), DECODE(taddr, NULL, 1, 0), last_call_et DESC, sid"
    " FETCH FIRST :cap ROWS ONLY"
)

SESSION_BY_SID = (
    "/* sharpit:oracle */ SELECT sid, serial#, username, schemaname, status, state, wait_class, event,"
    " wait_time_micro, last_call_et, sql_id, taddr,"
    " module, action, client_identifier, program, machine, service_name,"
    " blocking_session_status, blocking_instance, blocking_session,"
    " final_blocking_instance, final_blocking_session, row_wait_obj#"
    " FROM SYS.V_$SESSION"
    " WHERE sid = :sid"
    " AND (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " FETCH FIRST :cap ROWS ONLY"
)

TRANSACTIONS = (
    "/* sharpit:oracle */ SELECT addr, status, ROUND((SYSDATE - start_date) * 86400) AS age_seconds,"
    " used_ublk, used_urec"
    " FROM SYS.V_$TRANSACTION"
    " WHERE (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " ORDER BY start_date ASC"
    " FETCH FIRST :cap ROWS ONLY"
)

OPEN_CURSORS_STAT_ID = (
    "/* sharpit:oracle */ SELECT statistic# AS stat_id"
    " FROM SYS.V_$STATNAME"
    " WHERE name = 'opened cursors current'"
    " FETCH FIRST :cap ROWS ONLY"
)

SESSION_OPEN_CURSORS = (
    "/* sharpit:oracle */ SELECT sid, value AS open_cursors"
    " FROM SYS.V_$SESSTAT"
    " WHERE statistic# = :stat_id"
    " AND value > 0"
    " AND (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " ORDER BY value DESC, sid"
    " FETCH FIRST :cap ROWS ONLY"
)

CONTENDING_LOCKS = (
    "/* sharpit:oracle */ SELECT sid, type AS lock_type, id1, id2, lmode, request, block, ctime"
    " FROM SYS.V_$LOCK"
    " WHERE (request > 0 OR block > 0)"
    " AND (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " ORDER BY ctime DESC, sid"
    " FETCH FIRST :cap ROWS ONLY"
)

OBJECT_BY_ID = (
    "/* sharpit:oracle */ SELECT object_id, owner, object_name, subobject_name, object_type"
    " FROM SYS.ALL_OBJECTS"
    " WHERE object_id = :object_id"
    " FETCH FIRST :cap ROWS ONLY"
)

STATEMENTS_SCHEMA_SCOPED = (
    "/* sharpit:oracle */ SELECT s.sql_id, s.plan_hash_value, s.force_matching_signature, s.version_count,"
    " s.sql_text, s.executions, s.parse_calls, s.fetches, s.rows_processed,"
    " s.elapsed_time, s.cpu_time, s.user_io_wait_time, s.concurrency_wait_time,"
    " s.application_wait_time, s.buffer_gets, s.disk_reads, s.sorts"
    " FROM SYS.V_$SQLSTATS s"
    " WHERE (s.con_id = 0 OR s.con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " AND s.sql_text NOT LIKE '/* sharpit:%'"
    " AND EXISTS ("
    "SELECT 1 FROM SYS.V_$SQL c"
    " WHERE c.sql_id = s.sql_id"
    " AND c.con_id = s.con_id"
    " AND c.parsing_schema_name = :schema"
    " AND c.command_type IN (2, 3, 6, 7, 47, 189)"
    ")"
    " ORDER BY s.elapsed_time DESC, s.sql_id"
    " FETCH FIRST :cap ROWS ONLY"
)

STATEMENTS_SQLAREA_FALLBACK = (
    "/* sharpit:oracle */ SELECT sql_id, plan_hash_value, force_matching_signature, version_count,"
    " sql_text, executions, parse_calls, fetches, rows_processed,"
    " elapsed_time, cpu_time, user_io_wait_time, concurrency_wait_time,"
    " application_wait_time, buffer_gets, disk_reads, sorts"
    " FROM SYS.V_$SQLAREA"
    " WHERE (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " AND parsing_schema_name = :schema"
    " AND command_type IN (2, 3, 6, 7, 47, 189)"
    " AND sql_text NOT LIKE '/* sharpit:%'"
    " ORDER BY elapsed_time DESC, sql_id"
    " FETCH FIRST :cap ROWS ONLY"
)

# without sql_text: nothing here can leave out a statement that holds a password
STATEMENTS_CONTAINER_FALLBACK = (
    "/* sharpit:oracle */ SELECT sql_id, plan_hash_value, force_matching_signature, version_count,"
    " executions, parse_calls, fetches, rows_processed,"
    " elapsed_time, cpu_time, user_io_wait_time, concurrency_wait_time,"
    " application_wait_time, buffer_gets, disk_reads, sorts"
    " FROM SYS.V_$SQLSTATS"
    " WHERE (con_id = 0 OR con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID')))"
    " AND sql_text NOT LIKE '/* sharpit:%'"
    " ORDER BY elapsed_time DESC, sql_id"
    " FETCH FIRST :cap ROWS ONLY"
)
