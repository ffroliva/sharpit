"""Which SQL the Oracle panel may send: fixed, bounded SELECTs over allow-listed views that need no paid licence.

``queries.read`` applies the rules to each statement it is about to send. The scan of the source is a second net: it
finds a statement in every ``sql_*.py`` of the package and in ``queries.py`` before anything runs, one added later too.
"""

from __future__ import annotations

import ast
import re
import runpy
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, budget, oracle_error, state, undecodable

from sharpit.engine.collectors.oracle import queries
from sharpit.engine.collectors.oracle.common import State
from sharpit.engine.collectors.oracle.queries import DECODED_IN_PART, UNDECODED, VERSION_V_DOLLAR, read, reason_of
from sharpit.engine.collectors.oracle.safety import ALLOWED_OBJECTS, FORBIDDEN, MARKER, violations
from sharpit.engine.sqla.readonly import ORACLE_LOST, ORACLE_TIMED_OUT, ReadOnlyUnavailable

PACKAGE = Path(queries.__file__).parent
END = " FETCH FIRST :cap ROWS ONLY"
OWN_CONTAINER = "con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID'))"
_SQL_TEXT = re.compile(r"^\s*(?:/\*.*?\*/\s*)?SELECT\s|\bSELECT\b.*\bFROM\b", re.IGNORECASE | re.DOTALL)
_SQL_PART = re.compile(r"\b(?:SELECT|FROM|JOIN|WHERE|UNION|FETCH FIRST)\b")
_BUILDS_TEXT = {"replace", "format", "format_map", "translate"}


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list | tuple | set | frozenset):
        for item in value:
            yield from _strings(item)


def _holds_sql(path: Path) -> bool:
    return path.name == "queries.py" or path.name.startswith("sql_")


def statements(package: Path) -> dict[str, str]:
    """Every SQL string that the modules allowed to hold SQL define, by file and name."""
    return {
        f"{path.name}:{name}:{index}": sql
        for path in sorted(package.rglob("*.py"))
        if _holds_sql(path)
        for name, value in runpy.run_path(str(path)).items()
        if not name.startswith("__")
        for index, sql in enumerate(_strings(value))
        if _SQL_TEXT.search(sql) or sql.startswith(MARKER)
    }


# in a module that may hold SQL, a statement is a plain constant of the module, which ``statements`` sees
_HIDES_SQL = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef, ast.Call)


def _docstrings(tree: ast.AST) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, owners) and node.body and isinstance(node.body[0], ast.Expr)
    }


def _is_sql(node: ast.AST) -> bool:
    """A part of a statement, or a constant whose text is changed: ``NAME.replace(...)``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return bool(_SQL_TEXT.search(node.value) or _SQL_PART.search(node.value))
    if not (isinstance(node, ast.Attribute) and node.attr in _BUILDS_TEXT):
        return False
    return ast.unparse(node.value).rpartition(".")[2].isupper()


def misplaced_sql(package: Path) -> list[str]:
    """SQL in a module that may hold none, and SQL that is not a plain constant of a module that may. ``safety.py``
    names the words of SQL and sends nothing."""
    found: set[str] = set()
    for path in sorted(package.rglob("*.py")):
        if path.name == "safety.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skipped = _docstrings(tree)
        roots = [node for node in ast.walk(tree) if isinstance(node, _HIDES_SQL)] if _holds_sql(path) else [tree]
        found |= {
            f"{path.name}:{node.lineno}"  # type: ignore[attr-defined]
            for root in roots
            for node in ast.walk(root)
            if id(node) not in skipped and _is_sql(node)
        }
    return sorted(found)


# ported: OracleSqlSafetyTests.everyOracleSqlConstantIsPrefixedBoundedAllowListedAndPackFree
def test_every_statement_of_the_package_is_safe() -> None:
    assert {name: broken for name, sql in statements(PACKAGE).items() if (broken := violations(sql))} == {}


def test_the_check_sees_the_statements_of_the_foundation() -> None:
    names = {name.split(":")[1] for name in statements(PACKAGE)}
    assert names >= {
        "SESSION_CONTEXT",
        "VERSION_V_DOLLAR",
        "VERSION_PRODUCT_COMPONENT",
        "VERSION_PRODUCT_COMPONENT_LEGACY",
    }


def test_the_licence_list_is_bootuis_whole() -> None:
    assert (len(set(FORBIDDEN)), len(ALLOWED_OBJECTS)) == (44, 48)
    unmatched = [p for p in FORBIDDEN if not any(re.search(p, name, re.IGNORECASE) for name in LICENSED)]
    assert unmatched == []


# a statement, and the only rule it breaks
REFUSED = [
    ("SELECT 1 FROM SYS.DBA_USERS" + END, ["source", "name"]),
    ("SELECT 1 FROM DBA_TABLES" + END, ["source"]),
    ("SELECT 1 FROM APP.ORDERS" + END, ["source", "name"]),
    ("SELECT 1 FROM SYS.DUAL d JOIN ORDERS o ON o.id = 1" + END, ["source", "name"]),
    ("SELECT 1 FROM SYS.DUAL CROSS APPLY ORDERS" + END, ["source"]),
    ("SELECT 1 FROM (ORDERS)" + END, ["source"]),
    ('SELECT 1 FROM "SYS"."DUAL"' + END, ["sign", "source"]),
    ("SELECT 1 FROM SYS.DUAL@remote" + END, ["sign"]),
    ("SELECT /*+ PARALLEL */ 1 FROM SYS.DUAL" + END, ["sign"]),
    ("SELECT 1 FROM SYS.DUAL -- x" + END, ["sign"]),
    ("SELECT 1 FROM SYS.DUAL WHERE 'a = 1" + END, ["sign"]),
    ("SELECT 1 FROM SYS.DUAL; SELECT 2 FROM SYS.DUAL" + END, ["sign"]),
    ("SELECT 1 FROM SYS.DUAL d, SYS.DBA_HIST_SNAPSHOT h" + END, ["licence or privacy", "comma join", "name"]),
    ("SELECT 1 FROM SYS.DUAL d, ORDERS o" + END, ["comma join"]),
    ("SELECT 1 FROM (SELECT 1 AS n FROM SYS.DUAL), ORDERS" + END, ["comma join"]),
    ("SELECT 1 FROM SYS.DUAL d JOIN SYS.DUAL e ON (d.x = e.x), ORDERS" + END, ["comma join"]),
    ("SELECT UTL_HTTP.REQUEST('http://host') FROM SYS.DUAL" + END, ["name", "call"]),
    ("SELECT SYS.UTL_HTTP.REQUEST('http://host') FROM SYS.DUAL" + END, ["name", "call"]),
    ("SELECT UTL_INADDR . GET_HOST_ADDRESS FROM SYS.DUAL" + END, ["name"]),
    ("SELECT HTTPURITYPE('http://host') FROM SYS.DUAL" + END, ["call"]),
    ("SELECT 1FROM DBA_USERS" + END, ["number"]),
    ("SELECT 1 FROM SYS.DUAL WHERE 0=1UNION SELECT 1FROM DBA_USERS" + END, ["number"]),
    ("SELECT 1 FROM SYS.DUAL CROSS 1JOIN DBA_USERS" + END, ["number"]),
    ("SELECT 1e5FROM DBA_USERS" + END, ["number"]),
    ("SELECT 1.FROM DBA_USERS" + END, ["number"]),
    ("SELECT 0x1FROM DBA_USERS" + END, ["number"]),
    ("SELECT .5FROM DBA_USERS" + END, ["number", "name"]),
    ("SELECT d.1FROM DBA_USERS, (SELECT 1 FROM SYS.DUAL d)" + END, ["number"]),
    ("SELECT 'x'FROM DBA_USERS" + END, ["source"]),
    ("SELECT :cap FROM DBA_USERS" + END, ["source"]),
    ("SELECT COUNT(1)FROM DBA_USERS" + END, ["source"]),
    ("SELECT q'a ' a' FROM DBA_USERS WHERE 1 = q'a ' a'" + END, ["sign", "source"]),
    ("SELECT 1 FROM SYS.DUAL\u3000d" + END, ["sign"]),
    ("SELECT 1 FROM SYS.DUAL", ["row cap"]),
    ("DELETE FROM SYS.DUAL" + END, ["marker"]),
    ("SELECT name FROM SYS.V_$CON_SYSSTAT" + END, ["own container"]),
    (f"SELECT name FROM SYS.V_$CON_SYSSTAT WHERE 1=1 OR {OWN_CONTAINER}" + END, ["own container"]),
    (f"SELECT name FROM SYS.V_$CON_SYSSTAT WHERE {OWN_CONTAINER} OR 1=1" + END, ["own container"]),
    (f"SELECT name FROM SYS.V_$CON_SYSSTAT WHERE NOT (1=1 AND {OWN_CONTAINER})" + END, ["own container"]),
    (f"SELECT 1 AS x, {OWN_CONTAINER} FROM SYS.V_$CON_SYSSTAT" + END, ["own container"]),
    (
        f"SELECT a.name FROM SYS.V_$CON_SYSSTAT a JOIN SYS.V_$CON_SYSTEM_EVENT b ON b.x = a.x WHERE a.{OWN_CONTAINER}"
        + END,
        ["own container"],
    ),
]


@pytest.mark.parametrize(("body", "rules"), REFUSED)
def test_a_statement_that_breaks_a_rule_is_not_sent(body: str, rules: list[str]) -> None:
    conn = FakeOracleConnection({})
    refused = ""
    try:
        read(conn, MARKER + body, {}, 1, budget())
    except ValueError as error:
        refused = str(error)
    assert refused == f"An Oracle statement was not sent, because it breaks these rules: {', '.join(rules)}."
    assert conn.sent == []


def test_a_statement_without_the_marker_is_not_sent() -> None:
    assert violations("SELECT banner FROM SYS.V_$VERSION" + END) == ("marker",)


@pytest.mark.parametrize(
    "body",
    [
        "SELECT name FROM SYS.V_$CON_SYSSTAT WHERE " + OWN_CONTAINER,
        "SELECT s.name FROM SYS.V_$CON_SYSSTAT s WHERE s.name IN ('a') AND s." + OWN_CONTAINER,
        "SELECT 'a, b; \"c\" /* d */ @ -- e', TO_CHAR(t.x, 'YYYY-MM-DD\"T\"HH24') FROM SYS.ALL_TABLES t ORDER BY 1, 2",
        "SELECT t.a, NVL(m.b, 0) / 1.5 FROM SYS.ALL_TABLES t LEFT JOIN SYS.ALL_TAB_MODIFICATIONS m ON m.a = t.a"
        " WHERE t.owner = :owner AND EXISTS (SELECT 1 FROM SYS.ALL_LOBS l WHERE l.a = t.a) GROUP BY t.a, m.b",
        "SELECT n, SUM(c) FROM (SELECT i.n, COUNT(*) AS c FROM SYS.ALL_INDEXES i WHERE i.t IN ('A', 'B') GROUP BY i.n"
        " UNION ALL SELECT p.n, 1 AS c FROM SYS.ALL_IND_PARTITIONS p) GROUP BY n ORDER BY 2 DESC, n",
        "SELECT x FROM SYS.V_$RESOURCE_LIMIT WHERE (con_id = 0 OR " + OWN_CONTAINER + ")",
    ],
)
def test_a_statement_that_keeps_the_rules_is_sent(body: str) -> None:
    assert violations(MARKER + body + END) == ()


# one name for each pattern of the list
_LICENSED = """
    SYS.V_$ACTIVE_SESSION_HISTORY GV$ACTIVE_SESSION_HISTORY X$ASH SYS.DBA_HIST_SNAPSHOT CDB_HIST_SNAPSHOT
    AWR_ROOT_SNAPSHOT SYS.WRH$_SQLSTAT DBA_ADDM_TASKS DBA_ADVISOR_FINDINGS DBA_STREAMS_TP_COMPONENT
    DBMS_WORKLOAD_REPOSITORY DBMS_ADDM DBMS_PERF DBMS_UMF DBMS_AWRHUB DBMS_ADVISOR delta_disk_reads V$SQL_MONITOR
    V_$SQL_PLAN_MONITOR DBA_SQLSET_STATEMENTS DBMS_SQLTUNE.REPORT_SQL_MONITOR DBMS_AUTO_SQLTUNE DBMS_SQL_MONITOR
    DBMS_SQLPA DBMS_SQLDIAG DBMS_XPLAN V$CON_SYSMETRIC_HISTORY V$WAITCLASSMETRIC V$EVENTMETRIC V$FILEMETRIC_HISTORY
    V$SERVICEMETRIC V$SESSMETRIC V$IOFUNCMETRIC SYS.GV_$SESSION CONTAINERS( SYS.CDB_TABLES SYS.DBA_FREE_SPACE
    V$OPEN_CURSOR SYS.V_$SQL_BIND_CAPTURE other_xml sql_fulltext file_name host_name server_host
"""
LICENSED = _LICENSED.split()


@pytest.mark.parametrize("name", LICENSED)
def test_what_needs_a_licence_or_is_private_is_refused(name: str) -> None:
    assert "licence or privacy" in violations(f"{MARKER}SELECT {name} FROM SYS.DUAL{END}")


def test_a_statement_of_a_later_module_is_checked(tmp_path: Path) -> None:
    tmp_path = tmp_path / "deeper"
    tmp_path.mkdir()
    source = 'LATER = {"a": ("/* sharpit:oracle */ SELECT 1 FROM SYS.DBA_HIST_SNAPSHOT",)}\n'
    (tmp_path / "sql_later.py").write_text(source, encoding="utf-8")
    assert [violations(sql) for sql in statements(tmp_path).values()] == [
        ("row cap", "licence or privacy", "source", "name")
    ]


# ported: OracleSqlSafetyTests.noOtherOracleEngineClassConstructsRawSqlSelectStatements
def test_no_other_module_of_the_package_holds_sql() -> None:
    assert misplaced_sql(PACKAGE) == []


@pytest.mark.parametrize(
    ("file", "source", "expected"),
    [
        ("vitals.py", 'X = "select 1 from dual"', ["vitals.py:1"]),
        ("vitals.py", 'def f(t):\n    return f"/* m */ SELECT a FROM {t}"', ["vitals.py:2"]),
        ("sql_vitals.py", 'def f(t):\n    return "SELECT a FROM " + t', ["sql_vitals.py:2"]),
        ("sql_vitals.py", 'X = "SELECT a FROM SYS.DUAL"', []),
        ("vitals.py", '"""SELECT one FROM the docs."""', []),
        ("vitals.py", 'X = "a"\nY = " FROM SYS.DUAL"', ["vitals.py:2"]),
        ("vitals.py", "def f(q):\n    return q.VERSION.replace('a', 'b')", ["vitals.py:2"]),
        ("vitals.py", "def f(view):\n    return view.replace('a', 'b')", []),
        ("sql_vitals.py", "Y = X.replace('a', 'b')", ["sql_vitals.py:1"]),
        ("sql_vitals.py", 'class A(Enum):\n    X = "SELECT a FROM SYS.DUAL"', ["sql_vitals.py:2"]),
        ("sql_vitals.py", 'X = Statement(sql="SELECT a FROM SYS.DUAL")', ["sql_vitals.py:1"]),
    ],
)
def test_misplaced_sql_is_found(tmp_path: Path, file: str, source: str, expected: list[str]) -> None:
    (tmp_path / "deeper").mkdir()
    (tmp_path / "deeper" / file).write_text(source, encoding="utf-8")
    assert misplaced_sql(tmp_path) == expected


@pytest.mark.needs_sqlalchemy
@pytest.mark.parametrize("driver", ["oracledb", "oracledb_async"])
def test_the_read_only_transaction_lets_every_statement_through(driver: str) -> None:
    """The guard itself, on SQLAlchemy's Oracle dialect over a stand-in for the driver."""
    from tests.engine.test_sqla_read_only_oracle import SET, _engine, _outcome, _Server  # noqa: PLC0415

    server = _Server()
    every = statements(PACKAGE)
    binds = dict.fromkeys(re.findall(r":([a-z]\w*)", " ".join(every.values())), 1)
    result, _ran = _outcome(
        _engine(server, driver), server, lambda conn: [read(conn, sql, binds, 1, budget()) for sql in every.values()]
    )
    assert isinstance(result, list), result
    assert [len(rows.values) for rows in result] == [1] * len(every)
    assert [sql for sql in server.log if sql in every.values()] == list(every.values())
    assert SET in server.log


@pytest.mark.needs_sqlalchemy
def test_the_read_only_transaction_refuses_the_same_statement_as_a_delete() -> None:
    from tests.engine.test_sqla_read_only_oracle import _engine, _outcome, _Server  # noqa: PLC0415

    server = _Server()
    delete = VERSION_V_DOLLAR.replace("SELECT banner", "DELETE")
    result, _ran = _outcome(_engine(server), server, lambda conn: conn.exec_driver_sql(delete, {"cap": 2}))
    assert isinstance(result, ReadOnlyUnavailable)


# spike: SQLAlchemy leaves these names in upper case and turns the others to lower case
def test_rows_are_keyed_in_lower_case() -> None:
    conn = FakeOracleConnection({VERSION_V_DOLLAR: (["sid", "SERIAL#", "ROW_WAIT_OBJ#", "SIZE"], [(1, 2, 3, 4)])})
    rows = read(conn, VERSION_V_DOLLAR, {}, 1, budget())
    assert rows.values == [{"sid": 1, "serial#": 2, "row_wait_obj#": 3, "size": 4}]


SOURCE = "SYS.V_$SESSION"
TIMEOUT = f"Time budget or statement timeout reached while reading {SOURCE}; missing rows are unknown."
MISSING = f"Object {SOURCE} is missing or inaccessible to the connected account."
OLD = f"Object {SOURCE} does not expose a column required on this Oracle version."
LOST = "The Oracle connection became unusable; remaining sections were not queried."
OTHER = f"Could not read {SOURCE} on this server. Raw driver error text and SQL are withheld."
CODES = [
    ("ORA-00942", MISSING, "DENIED"),
    ("ORA-01031", MISSING, "DENIED"),
    ("ORA-00904", OLD, "UNAVAILABLE"),
    ("ORA-02003", OLD, "UNAVAILABLE"),
    ("ORA-01013", TIMEOUT, "UNAVAILABLE"),
    ("DPY-4024", TIMEOUT, "UNAVAILABLE"),
    ("ORA-00028", LOST, "UNAVAILABLE"),
    ("ORA-01012", LOST, "UNAVAILABLE"),
    ("ORA-03113", LOST, "UNAVAILABLE"),
    ("ORA-03114", LOST, "UNAVAILABLE"),
    ("ORA-03135", LOST, "UNAVAILABLE"),
    ("DPY-1001", LOST, "UNAVAILABLE"),
    ("DPY-4011", LOST, "UNAVAILABLE"),
    (
        "ORA-01466",
        f"Oracle could not read {SOURCE} in this read-only transaction (ORA-01466). Read again.",
        "UNAVAILABLE",
    ),
    ("ORA-00600", OTHER, "UNAVAILABLE"),
    ("DPY-3001", OTHER, "UNAVAILABLE"),
]


def test_the_codes_of_a_lost_connection_and_of_a_timeout_are_apart() -> None:
    assert frozenset() == ORACLE_LOST & ORACLE_TIMED_OUT
    assert reason_of(oracle_error("DPY-4011"), SOURCE) == LOST  # the session is asked before there is a State


def _ask(current: State) -> Any:
    return current.query("waits", SOURCE, VERSION_V_DOLLAR, {}, 1, "CONTAINER")


@pytest.mark.parametrize(("code", "reason", "readability"), CODES)
def test_a_statement_the_server_refuses_is_an_outcome(code: str, reason: str, readability: str) -> None:
    current = state(FakeOracleConnection({VERSION_V_DOLLAR: oracle_error(code)}))
    outcome = _ask(current)
    assert (outcome.rows, outcome.denied, outcome.reason) == (None, readability == "DENIED", reason)
    assert [(c["id"], c["source"], c["readability"], c["reason"]) for c in current.capabilities] == [
        ("v_$session", SOURCE, readability, reason)
    ]


@pytest.mark.parametrize(("code", "sent"), [("DPY-4011", 1), ("DPY-4024", 2), ("ORA-00942", 2)])
def test_only_a_lost_connection_ends_the_read(code: str, sent: int) -> None:
    conn = FakeOracleConnection({VERSION_V_DOLLAR: oracle_error(code)})
    current = state(conn)
    _ask(current)
    _ask(current)
    assert len(conn.sent) == sent


def test_no_statement_is_sent_after_the_budget() -> None:
    conn = FakeOracleConnection({})
    outcome = _ask(state(conn, budget=budget(free_looks=0)))
    assert (outcome.rows, outcome.denied, outcome.reason) == (None, False, TIMEOUT)
    assert conn.sent == []


@pytest.mark.parametrize("error", [ReadOnlyUnavailable("refused"), RuntimeError("defect")], ids=["refusal", "defect"])
def test_an_error_that_is_not_oracles_is_not_blamed_on_a_view(error: Exception) -> None:
    raised: object = None
    try:
        _ask(state(FakeOracleConnection({VERSION_V_DOLLAR: error})))
    except (ReadOnlyUnavailable, RuntimeError) as exc:
        raised = exc
    assert raised is error


BUDGET = "Read budget exhausted while consuming results; completed rows are retained and remaining rows are unknown."


@pytest.mark.parametrize(
    ("rows", "looks", "ended"),
    [
        ([("caf\ufffd",), ("b",)], 1, BUDGET),
        ([("caf\ufffd",), ("b",), ("c",)], 2, BUDGET),
        ([("caf\ufffd",), undecodable("hunter2")], 9, UNDECODED),
    ],
    ids=["out of time", "out of time and more rows", "a later text"],
)
def test_the_reason_of_a_null_value_stays_when_the_rows_end_early(rows: list[Any], looks: int, ended: str) -> None:
    conn = FakeOracleConnection({VERSION_V_DOLLAR: (["banner"], rows)})
    found = read(conn, VERSION_V_DOLLAR, {}, 2, budget(free_looks=looks))
    assert found.values[0] == {"banner": None}
    assert found.reason == f"{DECODED_IN_PART} {ended}"
