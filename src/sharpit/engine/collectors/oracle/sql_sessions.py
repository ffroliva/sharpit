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
