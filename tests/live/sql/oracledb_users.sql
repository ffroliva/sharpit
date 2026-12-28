-- The accounts of the live Oracle tests, created by SYS in FREEPDB1 of a throwaway server.
-- ported: OracleLiveFixture.initialize
-- tests/live/test_oracledb_panel.py sends one statement per semicolon and puts the server's password for &password.

-- The owner of the tables, with a login of its own.
CREATE USER sharpit_owner IDENTIFIED BY "&password" DEFAULT TABLESPACE users QUOTA 50M ON users;
GRANT CREATE SESSION, CREATE TABLE, CREATE SEQUENCE TO sharpit_owner;

-- An account that sees its own tables only: no grant on any view.
CREATE USER sharpit_tier1 IDENTIFIED BY "&password" DEFAULT TABLESPACE users QUOTA 10M ON users;
GRANT CREATE SESSION, CREATE TABLE TO sharpit_tier1;

-- A login that works in the schema of the owner: ALTER SESSION SET CURRENT_SCHEMA.
CREATE USER sharpit_split IDENTIFIED BY "&password";
GRANT CREATE SESSION TO sharpit_split;

-- The least-privilege reader: one READ grant per view, no SELECT_CATALOG_ROLE.
CREATE USER sharpit_reader IDENTIFIED BY "&password";
GRANT CREATE SESSION TO sharpit_reader;
GRANT READ ON SYS.V_$VERSION TO sharpit_reader;
GRANT READ ON SYS.V_$INSTANCE TO sharpit_reader;
GRANT READ ON SYS.V_$CONTAINERS TO sharpit_reader;
GRANT READ ON SYS.V_$RESOURCE_LIMIT TO sharpit_reader;
GRANT READ ON SYS.V_$CON_SYS_TIME_MODEL TO sharpit_reader;
GRANT READ ON SYS.V_$SYS_TIME_MODEL TO sharpit_reader;
GRANT READ ON SYS.V_$CON_SYSSTAT TO sharpit_reader;
GRANT READ ON SYS.V_$SYSSTAT TO sharpit_reader;
GRANT READ ON SYS.V_$SGAINFO TO sharpit_reader;
GRANT READ ON SYS.V_$PGASTAT TO sharpit_reader;
GRANT READ ON SYS.V_$SESSION TO sharpit_reader;
GRANT READ ON SYS.V_$TRANSACTION TO sharpit_reader;
GRANT READ ON SYS.V_$STATNAME TO sharpit_reader;
GRANT READ ON SYS.V_$SESSTAT TO sharpit_reader;
GRANT READ ON SYS.V_$LOCK TO sharpit_reader;
GRANT READ ON SYS.V_$SQLSTATS TO sharpit_reader;
GRANT READ ON SYS.V_$SQL TO sharpit_reader;
GRANT READ ON SYS.V_$SQLAREA TO sharpit_reader;
GRANT READ ON SYS.V_$CON_SYSTEM_EVENT TO sharpit_reader;
GRANT READ ON SYS.V_$SYSTEM_EVENT TO sharpit_reader;
GRANT READ ON SYS.DBA_SEGMENTS TO sharpit_reader;
GRANT READ ON SYS.V_$SEGMENT_STATISTICS TO sharpit_reader;
GRANT READ ON SYS.DBA_INDEX_USAGE TO sharpit_reader;
GRANT READ ON SYS.V_$INDEX_USAGE_INFO TO sharpit_reader;
GRANT READ ON SYS.DBA_TABLESPACES TO sharpit_reader;
GRANT READ ON SYS.DBA_TABLESPACE_USAGE_METRICS TO sharpit_reader;
GRANT READ ON SYS.DBA_DATA_FILES TO sharpit_reader;
GRANT READ ON SYS.DBA_TEMP_FREE_SPACE TO sharpit_reader;
GRANT READ ON SYS.V_$UNDOSTAT TO sharpit_reader;
GRANT READ ON SYS.V_$PARAMETER TO sharpit_reader;
