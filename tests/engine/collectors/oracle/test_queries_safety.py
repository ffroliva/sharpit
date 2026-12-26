"""Which SQL the Oracle panel may send: fixed, bounded SELECTs over allow-listed views that need no paid licence.

Every ``sql_*.py`` of the package is read here with ``queries.py``, so a statement added later is checked too.
"""

from __future__ import annotations

import ast
import re
import runpy
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, budget, oracle_error, state

from sharpit.engine.collectors.oracle import queries
from sharpit.engine.collectors.oracle.common import State
from sharpit.engine.collectors.oracle.queries import MARKER, VERSION_V_DOLLAR, read, reason_of
from sharpit.engine.sqla.readonly import ORACLE_LOST, ORACLE_TIMED_OUT, ReadOnlyUnavailable

PACKAGE = Path(queries.__file__).parent
END = " FETCH FIRST :cap ROWS ONLY"
OWN_CONTAINER = "con_id = TO_NUMBER(SYS_CONTEXT('USERENV', 'CON_ID'))"

# OracleSqlSafetyTests of BootUI 2.8.0, whole: the licence of the Diagnostics and Tuning Packs is at stake
FORBIDDEN = (
    r"\b(?:SYS\.)?V_?\$ACTIVE_SESSION_HISTORY\b",
    r"\b(?:SYS\.)?GV_?\$ACTIVE_SESSION_HISTORY\b",
    r"\bX\$ASH\b",
    r"\b(?:SYS\.)?DBA_HIST_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?CDB_HIST_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?AWR_(?:ROOT|PDB|CDB)_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?WR[HMI]\$_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?DBA_ADDM_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?DBA_ADVISOR_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?DBA_STREAMS_TP_[A-Z0-9_$]+\b",
    r"\bDBMS_WORKLOAD_REPOSITORY\b",
    r"\bDBMS_ADDM\b",
    r"\bDBMS_PERF\b",
    r"\bDBMS_UMF\b",
    r"\bDBMS_AWRHUB\b",
    r"\bDBMS_ADVISOR\b",
    r"\bDELTA_[A-Z0-9_]+\b",
    r"\b(?:SYS\.)?V_?\$SQL_MONITOR(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$SQL_PLAN_MONITOR\b",
    r"\b(?:SYS\.)?DBA_SQLSET(?:_[A-Z0-9_]+)?\b",
    r"\bDBMS_SQLTUNE\b",
    r"\bDBMS_AUTO_SQLTUNE\b",
    r"\bDBMS_SQL_MONITOR\b",
    r"\bDBMS_SQLPA\b",
    r"\bDBMS_SQLDIAG\b",
    r"\bDBMS_XPLAN\b",
    r"\b(?:SYS\.)?V_?\$(?:CON_)?SYSMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$WAITCLASSMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$EVENTMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$FILEMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$SERVICEMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?V_?\$SESSMETRIC\b",
    r"\b(?:SYS\.)?V_?\$IOFUNCMETRIC(?:_[A-Z0-9_]+)?\b",
    r"\b(?:SYS\.)?GV_?\$[A-Z0-9_$]+\b",
    r"\bCONTAINERS\s*\(",
    r"\b(?:SYS\.)?CDB_[A-Z0-9_$]+\b",
    r"\b(?:SYS\.)?(?:DBA|USER)_FREE_SPACE\b",
    r"\b(?:SYS\.)?V_?\$OPEN_CURSOR\b",
    r"\b(?:SYS\.)?V_?\$SQL_BIND_(?:CAPTURE|DATA)\b",
    r"\bOTHER_XML\b",
    r"\bSQL_FULLTEXT\b",
    r"\bFILE_NAME\b",
    r"\bHOST_NAME\b",
    r"\bSERVER_HOST\b",
)
_FORBIDDEN = [re.compile(pattern, re.IGNORECASE) for pattern in FORBIDDEN]
_SOURCE = re.compile(r"\b(?:FROM|JOIN)\b\s*(\S*)", re.IGNORECASE)
_COMMA_JOIN = re.compile(r"\bFROM\s+[\w$.]+(?:\s+\w+)?\s*,", re.IGNORECASE)
_SYS_OBJECT = re.compile(r"\bSYS\.[\w$]+", re.IGNORECASE)
_SQL_TEXT = re.compile(r"^\s*(?:/\*.*?\*/\s*)?SELECT\s|\bSELECT\b.*\bFROM\b", re.IGNORECASE | re.DOTALL)


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list | tuple | set | frozenset):
        for item in value:
            yield from _strings(item)


def statements(package: Path) -> dict[str, str]:
    """Every SQL string that the modules allowed to hold SQL define, by file and name."""
    found: dict[str, str] = {}
    for path in [package / "queries.py", *sorted(package.glob("sql_*.py"))]:
        if not path.exists():
            continue
        for name, value in runpy.run_path(str(path)).items():
            if name.startswith("__"):
                continue
            for index, sql in enumerate(_strings(value)):
                bare = sql.strip() in (MARKER.strip(), f"{MARKER}SELECT")  # what a statement starts with
                if not bare and (_SQL_TEXT.search(sql) or sql.startswith(MARKER)):
                    found[f"{path.name}:{name}:{index}"] = sql
    return found


def violations(sql: str) -> list[str]:
    """The rules a statement breaks."""
    body = sql.removeprefix(MARKER)
    sources = [source for source in _SOURCE.findall(body) if not source.startswith("(")]
    named = {name.upper() for name in _SYS_OBJECT.findall(body)}
    broken = [f"forbidden {p.pattern}" for p in _FORBIDDEN if p.search(sql)]
    rules = {
        "marker": sql.startswith(MARKER + "SELECT "),
        "bound": sql.endswith(END),
        "SYS": all(source.upper().startswith("SYS.") for source in sources),
        "comma join": not _COMMA_JOIN.search(body),
        "allow-list": named <= queries.ALLOWED_OBJECTS,
        "container": "SYS.V_$CON_" not in body.upper() or OWN_CONTAINER in body,
        "second statement": ";" not in sql,
    }
    return broken + [rule for rule, kept in rules.items() if not kept]


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _docstrings(tree: ast.AST) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, owners) and node.body and isinstance(node.body[0], ast.Expr)
    }


def misplaced_sql(package: Path) -> list[str]:
    """SQL text in a module that may hold none, and SQL that a function of any module puts together."""
    found: list[str] = []
    for path in sorted(package.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skipped = _docstrings(tree)
        holds_sql = path.name == "queries.py" or path.name.startswith("sql_")
        roots = [node for node in ast.walk(tree) if isinstance(node, _FUNCTIONS)] if holds_sql else [tree]
        found += [
            f"{path.name}:{node.lineno}"
            for root in roots
            for node in ast.walk(root)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skipped
            and _SQL_TEXT.search(node.value)
        ]
    return found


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
    assert (len(set(FORBIDDEN)), len(queries.ALLOWED_OBJECTS)) == (44, 48)


@pytest.mark.parametrize(
    ("body", "rule"),
    [
        ("SELECT 1 FROM SYS.DBA_HIST_SQLSTAT" + END, "allow-list"),
        ("SELECT 1 FROM DBA_TABLES" + END, "SYS"),
        ("SELECT 1 FROM APP.ORDERS" + END, "SYS"),
        ('SELECT 1 FROM "SYS"."DUAL"' + END, "SYS"),
        ("SELECT 1 FROM SYS.DUAL d, ORDERS o" + END, "comma join"),
        ("SELECT 1 FROM SYS.DUAL", "bound"),
        ("DELETE FROM SYS.DUAL" + END, "marker"),
        ("SELECT name FROM SYS.V_$CON_SYSSTAT" + END, "container"),
        ("SELECT 1 FROM SYS.DUAL; SELECT 2 FROM SYS.DUAL" + END, "second statement"),
        ("SELECT name FROM SYS.V_$CON_SYSSTAT WHERE " + OWN_CONTAINER + END, None),
        ("SELECT n FROM (SELECT 1 AS n FROM SYS.DUAL)" + END, None),
    ],
)
def test_the_check_finds_a_broken_rule(body: str, rule: str | None) -> None:
    assert [name for name in violations(MARKER + body) if not name.startswith("forbidden")] == ([rule] if rule else [])


@pytest.mark.parametrize(
    "name",
    [
        "SYS.V_$ACTIVE_SESSION_HISTORY",
        "SYS.DBA_HIST_SNAPSHOT",
        "SYS.V_$SQL_MONITOR",
        "SYS.GV_$SESSION",
        "SYS.CDB_TABLES",
        "DBMS_SQLTUNE.REPORT_SQL_MONITOR",
        "V$OPEN_CURSOR",
        "SYS.DBA_FREE_SPACE",
        "sql_fulltext",
        "SYS.V_$SQL_BIND_CAPTURE",
        "file_name",
        "host_name",
    ],
)
def test_the_check_finds_what_needs_a_licence_or_is_private(name: str) -> None:
    broken = violations(f"{MARKER}SELECT {name} FROM SYS.DUAL{END}")
    assert [rule for rule in broken if rule.startswith("forbidden")] != []


def test_a_statement_of_a_later_module_is_checked(tmp_path: Path) -> None:
    source = 'LATER = {"a": ("/* sharpit:oracle */ SELECT 1 FROM SYS.DBA_HIST_SNAPSHOT",)}\n'
    (tmp_path / "sql_later.py").write_text(source, encoding="utf-8")
    assert [violations(sql) != [] for sql in statements(tmp_path).values()] == [True]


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
    ],
)
def test_misplaced_sql_is_found(tmp_path: Path, file: str, source: str, expected: list[str]) -> None:
    (tmp_path / file).write_text(source, encoding="utf-8")
    assert misplaced_sql(tmp_path) == expected


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT banner FROM SYS.V_$VERSION" + END,
        MARKER + "SELECT banner FROM SYS.V_$VERSION",
        MARKER + "DELETE FROM SYS.DUAL" + END,
        MARKER + "SELECT 1 FROM APP.ORDERS" + END,
        MARKER + "SELECT 1 FROM SYS.V_$ACTIVE_SESSION_HISTORY" + END,
    ],
)
def test_an_unknown_statement_is_not_sent(sql: str) -> None:
    conn = FakeOracleConnection({})
    refused = ""
    try:
        read(conn, sql, {}, 1, budget())
    except ValueError as error:
        refused = str(error)
    assert refused.startswith("Oracle collectors re")
    assert conn.sent == []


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


@pytest.mark.parametrize(("code", "reason", "_readability"), CODES)
def test_an_error_is_named_by_its_code_without_its_text(code: str, reason: str, _readability: str) -> None:
    assert reason_of(oracle_error(code), SOURCE) == reason


def test_the_codes_of_a_lost_connection_and_of_a_timeout_are_apart() -> None:
    assert frozenset() == ORACLE_LOST & ORACLE_TIMED_OUT


def _ask(current: State) -> Any:
    return current.query(SOURCE, VERSION_V_DOLLAR, {}, 1, "CONTAINER")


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
