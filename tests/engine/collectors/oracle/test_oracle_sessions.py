"""The sessions and locks. ``USER`` is the row of BootUI's ``FakeOracleServer``. The other rows are constructed for one
rule each; no server answered here."""

from __future__ import annotations

from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, budget, oracle_error, state, undecodable

from sharpit.engine.collectors.oracle import sessions, sql_vitals, vitals
from sharpit.engine.collectors.oracle import sql_sessions as sql
from sharpit.engine.collectors.oracle.common import State, data_source
from sharpit.engine.collectors.oracle.limits import RowLimits
from sharpit.engine.masking import MASK, Exposure, Masker

USER: dict[str, Any] = {
    "sid": 99,
    "SERIAL#": 1234,
    "username": "APP",
    "schemaname": "APP",
    "status": "ACTIVE",
    "state": "WAITED SHORT TIME",
    "wait_class": "Other",
    "event": "SQL*Net message to client",
    "wait_time_micro": 0,
    "last_call_et": 1,
    "sql_id": "abc123def4567",
    "taddr": "0000000099",
    "module": "bootui-sample",
    "action": "orders",
    "client_identifier": None,
    "program": "JDBC Thin Client",
    "machine": "localhost",
    "service_name": "freepdb1",
    "blocking_session_status": "NO HOLDER",
    "blocking_instance": None,
    "blocking_session": None,
    "final_blocking_instance": None,
    "final_blocking_session": None,
    "ROW_WAIT_OBJ#": -1,
}
TRANSACTION = ("0000000099", "ACTIVE", 4, 2, 12)
TRANSACTION_COLUMNS = ("addr", "status", "age_seconds", "used_ublk", "used_urec")
LOCK = (99, "TM", 71, 0, 3, 0, 1, 60)
LOCK_COLUMNS = ("sid", "lock_type", "id1", "id2", "lmode", "request", "block", "ctime")
OBJECT_COLUMNS = ("object_id", "owner", "object_name", "subobject_name", "object_type")
WAITING = {"state": "WAITING", "ROW_WAIT_OBJ#": 71}
Answer = Any


def _users(*changes: dict[str, Any]) -> Answer:
    return tuple(USER), [tuple((USER | change).values()) for change in changes]


def _blocked(sid: int, by: int, **change: Any) -> dict[str, Any]:
    return {"sid": sid, "blocking_session_status": "VALID", "blocking_instance": 1, "blocking_session": by} | change


def _collect(*users: dict[str, Any], answers: dict[str, Answer] | None = None, **options: Any) -> State:
    known = {
        sql.SESSIONS: _users(*users),
        sql.OPEN_CURSORS_STAT_ID: (("stat_id",), [(5,)]),
        sql.OBJECT_BY_ID: (OBJECT_COLUMNS, [(71, "APP", "ORDERS", None, "TABLE")]),
    }
    current = state(FakeOracleConnection(known | (answers or {})), **options)
    current.instance_number, current.timed, current.one_clock = "1", True, True
    sessions.collect(current)
    return current


def _section(current: State) -> dict[str, Any]:
    return next(dict(section) for section in data_source(current)["sections"] if section["id"] == "sessions")


def _asked(current: State, statement: str) -> list[dict[str, Any]]:
    return [binds for sent, binds in current.conn.sent if sent == statement]


def _column(current: State, *names: str) -> list[Any]:
    rows: list[dict[str, Any]] = [dict(session) for session in current.sessions]
    return [tuple(row[name] for name in names) if len(names) > 1 else row[names[0]] for row in rows]


def _with_clock(answer: Answer) -> State:
    """The sessions after the settings, which say whether SYSDATE and START_DATE come from one clock."""
    known = {
        sql.SESSIONS: _users({}),
        sql.TRANSACTIONS: (TRANSACTION_COLUMNS, [TRANSACTION]),
        sql_vitals.PARAMETERS: answer,
    }
    current = state(FakeOracleConnection(known))
    vitals.collect(current)
    sessions.collect(current)
    return current


def _clock(*values: str | None) -> Answer:
    return _parameters(*(("time_at_dbtimezone", value) for value in values))


def _parameters(*known: tuple[str, str | None]) -> Answer:
    names = ("name", "value", "isdefault", "ismodified", "ispdb_modifiable")
    return names, [(name, value, "TRUE", "FALSE", "TRUE") for name, value in known]


# measured on Oracle Database Free 23.26 with the time zone +05:30 for the container: SYSDATE follows it with USER_SQL
# and DATABASE, START_DATE does not. A transaction of a second had the ages 19801 and, with the year 26, 63114076807.
@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        (_clock("off"), 4),
        (_clock(), 4),  # assumed for a server without the parameter, not measured
        (_clock("USER_SQL"), None),
        (_clock("DATABASE"), None),
        (_clock(None), None),
        (_parameters(("fixed_date", None)), 4),
        (_parameters(("fixed_date", "NONE")), 4),
        (_parameters(("fixed_date", "2026-01-01-00:00:00")), None),
        (_parameters(("sysdate_at_dbtimezone", "FALSE")), 4),  # of Autonomous Database: documented, not measured
        (_parameters(("sysdate_at_dbtimezone", "TRUE")), None),
        (_parameters(("sysdate_at_dbtimezone", None)), None),
        (oracle_error("ORA-00942"), None),
        ((_clock()[0], [("processes", "300", "TRUE", "FALSE", "TRUE")] * (RowLimits().max_settings + 1)), None),
        ((_clock()[0], [undecodable("hunter2")]), None),
    ],
    ids=[
        "off",
        "no such parameter",
        "user_sql",
        "database",
        "no value",
        "no fixed date",
        "fixed date none",
        "a fixed date",
        "sysdate of the server",
        "sysdate of the container",
        "sysdate unknown",
        "denied",
        "cut before it",
        "lost before it",
    ],
)
def test_the_age_of_a_transaction_is_unknown_unless_the_server_has_one_clock(answer: Answer, shown: int | None) -> None:
    current = _with_clock(answer)
    assert _column(current, "transactionAgeSeconds", "transactionStatus") == [(shown, "ACTIVE")]


@pytest.mark.parametrize(("value", "said"), [("off", False), ("USER_SQL", True)])
def test_the_section_says_why_the_ages_are_unknown(value: str, said: bool) -> None:
    assert ("TIME_AT_DBTIMEZONE" in str(_section(_with_clock(_clock(value)))["reason"])) is said


def test_the_parameters_of_the_clock_are_no_settings_of_the_report() -> None:
    known = _parameters(("fixed_date", None), ("sysdate_at_dbtimezone", "FALSE"), ("time_at_dbtimezone", "off"))
    assert [setting["name"] for setting in _with_clock(known).settings] == []


@pytest.mark.parametrize("name", ["fixed_date", "sysdate_at_dbtimezone", "time_at_dbtimezone"])
def test_the_server_is_asked_for_each_parameter_of_the_clock(name: str) -> None:
    assert f"'{name}'" in sql_vitals.PARAMETERS


# ported: OracleInsightServiceTests.collectsPrivilegedSectionsComputesDeltasAndRedactsStatementLiterals
def test_a_session_with_its_transaction_and_its_open_cursors() -> None:
    current = _collect(
        {},
        answers={
            sql.TRANSACTIONS: (TRANSACTION_COLUMNS, [TRANSACTION]),
            sql.SESSION_OPEN_CURSORS: (("sid", "open_cursors"), [(99, 42)]),
        },
    )
    assert current.sessions == [
        {
            "sid": "99",
            "serialNumber": "1234",
            "bootUiProbe": False,
            "username": "APP",
            "schemaName": "APP",
            "status": "ACTIVE",
            "state": "WAITED SHORT TIME",
            "waitClass": "On CPU / idle",
            "event": None,
            "waitTimeMs": None,
            "lastCallSeconds": 1,
            "sqlId": "abc123def4567",
            "module": "bootui-sample",
            "action": "orders",
            "clientIdentifier": None,
            "program": "JDBC Thin Client",
            "machine": "localhost",
            "serviceName": "freepdb1",
            "openCursors": "42",
            "transactionStatus": "ACTIVE",
            "transactionAgeSeconds": 4,
            "undoBlocks": "2",
            "undoRecords": "12",
            "blockingStatus": None,
            "blockingInstance": None,
            "blockingSid": None,
            "finalBlockingInstance": None,
            "finalBlockingSid": None,
            "waitedObjectOwner": None,
            "waitedObjectName": None,
        }
    ]
    assert (_section(current)["status"], _section(current)["reason"]) == ("AVAILABLE", None)
    assert _asked(current, sql.SESSION_OPEN_CURSORS) == [{"stat_id": 5, "cap": 201}]


def test_the_session_of_sharpit_is_marked() -> None:
    assert _column(_collect({}, {"sid": 42}), "sid", "bootUiProbe") == [("99", False), ("42", True)]


def test_a_session_without_a_counter_has_unknown_open_cursors() -> None:
    current = _collect({}, answers={sql.SESSION_OPEN_CURSORS: (("sid", "open_cursors"), [(7, 1)])})
    assert _column(current, "openCursors") == [None]


def test_sessions_without_a_readable_id_share_no_open_cursors() -> None:
    answers = {sql.SESSION_OPEN_CURSORS: (("sid", "open_cursors"), [(None, 1), (None, 2)])}
    assert _column(_collect({"sid": None}, {"sid": None}, answers=answers), "openCursors") == [None, None]


def test_sessions_without_a_readable_address_share_no_transaction() -> None:
    first, second = "00\ufffdA", "00\ufffdB"
    rows = [(address, *TRANSACTION[1:]) for address in (first, second)]
    current = _collect({"taddr": first}, {"taddr": second}, answers={sql.TRANSACTIONS: (TRANSACTION_COLUMNS, rows)})
    assert _column(current, "undoBlocks", "transactionAgeSeconds") == [(None, None)] * 2


# python-oracledb returns a RAW column as bytes, where JDBC returns hexadecimal text
@pytest.mark.parametrize(
    ("taddr", "addr"),
    [
        ("00000000A1B2C3D4", bytes.fromhex("00000000A1B2C3D4")),
        (bytes.fromhex("00000000A1B2C3D4"), bytes.fromhex("00000000A1B2C3D4")),
        ("00000000a1b2c3d4 ", "00000000A1B2C3D4"),
    ],
)
def test_a_transaction_is_found_by_an_address_of_either_type(taddr: Any, addr: Any) -> None:
    current = _collect({"taddr": taddr}, answers={sql.TRANSACTIONS: (TRANSACTION_COLUMNS, [(addr, *TRANSACTION[1:])])})
    assert _column(current, "transactionStatus", "transactionAgeSeconds") == [("ACTIVE", 4)]


@pytest.mark.parametrize(("taddr", "status"), [("0000000099", "OPEN"), (None, None), ("", None)])
def test_a_transaction_that_was_not_read_is_open_and_its_age_unknown(taddr: Any, status: str | None) -> None:
    current = _collect({"taddr": taddr}, answers={sql.TRANSACTIONS: (TRANSACTION_COLUMNS, [(None, "X", 1, 1, 1)])})
    assert _column(current, "transactionStatus", "transactionAgeSeconds", "undoBlocks") == [(status, None, None)]


# ---- blockers -------------------------------------------------------------------------------------------------------


def test_a_blocker_outside_the_list_is_looked_up() -> None:
    current = _collect(_blocked(99, by=7), answers={sql.SESSION_BY_SID: _users({"sid": 7})})
    assert _asked(current, sql.SESSION_BY_SID) == [{"sid": 7, "cap": 2}]
    assert _column(current, "sid", "blockingStatus", "blockingInstance", "blockingSid") == [
        ("99", "VALID", "1", "7"),
        ("7", None, None, None),
    ]


GONE = "A session that blocks another was not found; it may have ended or run in another container."


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (_users(), GONE),
        (_users({"sid": 7}), None),
        (oracle_error("ORA-00942"), "Object SYS.V_$SESSION is missing or inaccessible to the connected account."),
        (
            undecodable("hunter2"),
            "The driver could not decode a text; completed rows are retained and remaining rows are unknown.",
        ),
    ],
    ids=["gone", "found", "denied", "not decoded"],
)
def test_a_blocker_that_was_looked_up_and_not_found_is_stated(answer: Answer, reason: str | None) -> None:
    current = state(FakeOracleConnection({sql.SESSIONS: _users(_blocked(99, by=7)), sql.SESSION_BY_SID: answer}))
    current.instance_number, raised = "1", None
    try:
        sessions.collect(current)
    except UnicodeError as error:
        raised = error
    assert raised is None
    assert _section(current)["reason"] == reason


@pytest.mark.parametrize(("blockers", "truncated"), [(10, False), (11, True)])
def test_at_most_ten_blockers_are_looked_up(blockers: int, truncated: bool) -> None:
    current = _collect(*[_blocked(100 + n, by=n) for n in range(1, blockers + 1)])
    assert [binds["sid"] for binds in _asked(current, sql.SESSION_BY_SID)] == list(range(1, 11))
    assert _section(current)["truncated"] is truncated


@pytest.mark.parametrize(
    "change",
    [
        {"blocking_session": 99},
        {"blocking_instance": 2},
        {"blocking_session_status": "GLOBAL"},
        {"blocking_session_status": "NOT IN WAIT"},
        {"blocking_session_status": None},
        {"blocking_session": None},
    ],
)
def test_only_an_absent_blocker_of_this_instance_is_looked_up(change: dict[str, Any]) -> None:
    current = _collect(_blocked(99, by=7) | change)
    assert _column(current, "sid") == ["99"]
    assert _asked(current, sql.SESSION_BY_SID) == []


def test_one_blocker_of_many_sessions_is_looked_up_once() -> None:
    current = _collect(_blocked(99, by=7), _blocked(98, by=7, blocking_instance=None))
    assert _asked(current, sql.SESSION_BY_SID) == [{"sid": 7, "cap": 2}]


@pytest.mark.parametrize(
    ("status", "shown"),
    [
        ("VALID", ("VALID", "1", "7", "1", "8")),
        ("GLOBAL", ("GLOBAL", "1", "7", "1", "8")),
        ("UNKNOWN", (None, None, None, None, None)),
    ],
)
def test_a_blocker_is_shown_only_with_a_status_that_makes_it_valid(status: str, shown: tuple[Any, ...]) -> None:
    final = {"final_blocking_instance": 1, "final_blocking_session": 8}
    current = _collect(_blocked(99, by=7, blocking_session_status=status) | final)
    keys = ("blockingStatus", "blockingInstance", "blockingSid", "finalBlockingInstance", "finalBlockingSid")
    assert _column(current, *keys) == [shown]


# ---- what a session waits for ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("timed", "micros", "shown"), [(True, 0, 0.0), (True, 2500, 2.5), (None, 0, None), (False, 2500, None)]
)
def test_a_wait_and_a_time_that_was_not_measured(timed: bool | None, micros: int, shown: float | None) -> None:
    current = state(FakeOracleConnection({sql.SESSIONS: _users(WAITING | {"wait_time_micro": micros})}))
    current.timed = timed
    sessions.collect(current)
    assert _column(current, "waitClass", "event", "waitTimeMs") == [("Other", "SQL*Net message to client", shown)]


@pytest.mark.parametrize(("part", "name"), [(None, "ORDERS"), ("P2026", "ORDERS (P2026)")])
def test_the_object_a_session_waits_for_is_named(part: str | None, name: str) -> None:
    current = _collect(WAITING, answers={sql.OBJECT_BY_ID: (OBJECT_COLUMNS, [(71, "APP", "ORDERS", part, "TABLE")])})
    assert _column(current, "waitedObjectOwner", "waitedObjectName") == [("APP", name)]
    assert _asked(current, sql.OBJECT_BY_ID) == [{"object_id": 71, "cap": 2}]


@pytest.mark.parametrize("change", [{"state": "WAITED SHORT TIME"}, {"ROW_WAIT_OBJ#": 0}, {"ROW_WAIT_OBJ#": -1}])
def test_a_session_that_waits_for_no_object_asks_for_none(change: dict[str, Any]) -> None:
    current = _collect(WAITING | change)
    assert _column(current, "waitedObjectName") == [None]
    assert _asked(current, sql.OBJECT_BY_ID) == []


@pytest.mark.parametrize(
    ("objects", "reason"),
    [(25, None), (26, "Only 25 objects are looked up by their id; the names of the others are unknown.")],
)
def test_at_most_25_objects_are_looked_up(objects: int, reason: str | None) -> None:
    waits = [WAITING | {"sid": 100 + n, "ROW_WAIT_OBJ#": n} for n in range(1, objects + 1)]
    current = _collect(*waits, waits[0])
    assert [binds["object_id"] for binds in _asked(current, sql.OBJECT_BY_ID)] == list(range(1, 26))
    assert _section(current)["reason"] == reason


# ---- what may be shown ----------------------------------------------------------------------------------------------

NAMED = {
    "username": "ALICE",
    "schemaname": "SALES",
    "module": "checkout",
    "action": "pay",
    "client_identifier": "user-4711",
    "program": "uvicorn",
    "machine": "alice-laptop",
    "service_name": "salespdb",
}
SHOWN = ("username", "schemaName", "program", "machine", "serviceName", "module", "action", "clientIdentifier")


@pytest.mark.parametrize(
    ("exposure", "shown"),
    [
        (Exposure.METADATA_ONLY, (MASK, MASK, MASK, MASK, MASK, None, None, None)),
        (
            Exposure.MASKED,
            ("ALICE", "SALES", "uvicorn", "alice-laptop", "salespdb", "checkout", "pay", f"user-{MASK}"),
        ),
        (Exposure.FULL, ("ALICE", "SALES", "uvicorn", "alice-laptop", "salespdb", "checkout", "pay", "user-4711")),
    ],
)
def test_the_names_of_users_and_clients_follow_the_exposure(exposure: Exposure, shown: tuple[Any, ...]) -> None:
    current = _collect(WAITING | NAMED, masker=Masker(exposure, True), exposure=exposure)
    assert _column(current, *SHOWN) == [shown]


CLIENT = ("module", "action", "client_identifier", "program")
CLIENT_SHOWN = ("module", "action", "clientIdentifier", "program")


@pytest.mark.parametrize("mask_secrets", [True, False])
@pytest.mark.parametrize(
    ("said", "shown"),
    [
        ("user4711", f"user{MASK}"),
        ("user_4711", f"user_{MASK}"),
        ("user-4711", f"user-{MASK}"),
        ("4711", MASK),
        ("a1b22 7", f"a{MASK}b{MASK} {MASK}"),
        ("user \u0664\u0667\u0661\u0661", f"user {MASK}"),
        ("scott/tiger@db7", f"{MASK}@db{MASK}"),
        ("checkout", "checkout"),
    ],
)
def test_a_number_in_what_a_client_says_of_itself_is_hidden(said: str, shown: str, mask_secrets: bool) -> None:
    current = _collect(dict.fromkeys(CLIENT, said), masker=Masker(Exposure.MASKED, mask_secrets))
    assert _column(current, *CLIENT_SHOWN) == [(shown,) * 4]


def test_a_number_in_what_a_client_says_of_itself_is_shown_in_full() -> None:
    full = Exposure.FULL
    current = _collect(dict.fromkeys(CLIENT, "user4711"), masker=Masker(full, True), exposure=full)
    assert _column(current, *CLIENT_SHOWN) == [("user4711",) * 4]


HOME = "/home/alice/shop"


@pytest.mark.parametrize("mask_secrets", [True, False])
@pytest.mark.parametrize(
    ("program", "shown"),
    [
        (f"{HOME}/bin/python", "python"),
        ("C:\\Users\\alice\\shop\\python.exe", "python.exe"),
        ("C:\\Users\\alice/shop/python.exe", "python.exe"),
        ("\\\\server\\alice\\python.exe", "python.exe"),
        (f"{HOME}/bin/python3.12", f"python{MASK}.{MASK}"),
        (f"{HOME}/", MASK),
        ("C:\\Users\\alice\\", MASK),
        (f"{'/alice' * 12}/python", "python"),
        (f"{'/alice' * 100}/python", MASK),
        ("python@alice-laptop (TNS V-V)", "python@alice-laptop (TNS V-V)"),
        ("JDBC Thin Client", "JDBC Thin Client"),
        (f"/{'a' * 47}", MASK),  # as long as the column: the server may have cut it inside a folder
        (f"/{'a' * 43}", "a" * 43),
        (f"/{'é' * 41}", MASK),
    ],
)
def test_a_program_is_shown_without_its_folders(program: str, shown: str, mask_secrets: bool) -> None:
    current = _collect({"program": program}, masker=Masker(Exposure.MASKED, mask_secrets))
    assert _column(current, "program") == [shown]


def test_what_the_masker_hides_whole_stays_hidden_in_a_program() -> None:
    address = "".join(["https://u:", "tiger", "@h/last"])
    assert _column(_collect({"program": address}), "program") == [MASK]


@pytest.mark.parametrize(
    ("exposure", "shown"), [(Exposure.METADATA_ONLY, MASK), (Exposure.FULL, f"{HOME}/bin/python3.12")]
)
def test_the_folders_of_a_program_are_shown_in_full_only(exposure: Exposure, shown: str) -> None:
    said = {"program": f"{HOME}/bin/python3.12"}
    assert _column(_collect(said, masker=Masker(exposure, True), exposure=exposure), "program") == [shown]


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.FULL])
def test_a_password_in_the_names_of_users_and_clients_is_hidden(exposure: Exposure) -> None:
    password = "".join(["ti", "ger", "42"])
    current = _collect(dict.fromkeys(NAMED, f"scott/{password}@db"), masker=Masker(exposure, True), exposure=exposure)
    assert _column(current, *SHOWN) == [(f"{MASK}@db",) * len(SHOWN)]


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.METADATA_ONLY])
def test_a_token_in_the_names_of_users_and_clients_is_hidden(exposure: Exposure) -> None:
    token = "".join(["ghp", "_", "a1B2c3D4e5" * 4])
    current = _collect(dict.fromkeys(NAMED, token), masker=Masker(exposure, True), exposure=exposure)
    assert len(current.sessions) == 1
    assert token not in str(current.sessions)


CUT_NAMES = (
    "A name of a client that is about as long as its column is withheld: the server may have cut it, and a secret "
    "without its end is not recognised."
)
ADDRESS = "".join(["sync postgresql", "://", "reporting:", "horse-battery-" * 4])  # its "@" was cut off


def _name(column: str, said: str, exposure: Exposure = Exposure.MASKED, mask_secrets: bool = True) -> State:
    return _collect({column: said}, masker=Masker(exposure, mask_secrets), exposure=exposure)


@pytest.mark.parametrize("mask_secrets", [True, False])
@pytest.mark.parametrize("column", ["module", "action"])
@pytest.mark.parametrize(
    ("said", "hidden"),
    [
        ("a" * 60, False),
        ("a" * 61, True),
        ("a" * 64, True),
        ("a" * 65, True),
        ("é" * 30, False),
        ("é" * 31, True),
        (ADDRESS[:64], True),
    ],
    ids=["60", "61", "64", "65", "60 in 2-byte signs", "62 in 2-byte signs", "an address without its end"],
)
def test_a_name_that_the_server_may_have_cut_is_hidden(
    column: str, said: str, hidden: bool, mask_secrets: bool
) -> None:
    current = _name(column, said, mask_secrets=mask_secrets)
    assert _column(current, column) == [MASK if hidden else said]
    assert _section(current)["reason"] == (CUT_NAMES if hidden else None)


@pytest.mark.parametrize(
    ("size", "hidden"),
    [(44, False), (45, True), (48, True), (49, False), (80, False), (81, True), (84, True), (85, True)],
)
def test_a_program_that_the_server_may_have_cut_is_hidden(size: int, hidden: bool) -> None:
    said = "a" * size
    assert _column(_name("program", said), "program") == [MASK if hidden else said]


@pytest.mark.parametrize(
    ("said", "hidden"),
    [("a" * 64, False), ("a" * 59 + "/", False), ("a" * 60 + "/", True), ("a" * 60 + ":", True)],
    ids=["a host", "a short path", "a path", "an address"],
)
def test_a_machine_that_the_server_may_have_cut_is_hidden_unless_it_is_a_host(said: str, hidden: bool) -> None:
    assert _column(_name("machine", said), "machine") == [MASK if hidden else said]


# measured on Oracle Database Free 23.26: the server refuses a longer one with ORA-28264, so none was cut
def test_a_client_identifier_as_long_as_its_column_is_whole() -> None:
    current = _name("client_identifier", "a" * 64)
    assert _column(current, "clientIdentifier") == ["a" * 64]
    assert _section(current)["reason"] is None


CUT = {"module": 64, "action": 64, "program": 84, "machine": 64}


def test_a_cut_address_is_hidden_in_full_too() -> None:
    full, said = Exposure.FULL, {column: ADDRESS.ljust(84, "x")[:size] for column, size in CUT.items()}
    current = _collect(said, masker=Masker(full, False), exposure=full)
    assert _column(current, *CUT) == [(MASK,) * 4]
    assert _section(current)["reason"] == CUT_NAMES


def test_another_long_name_is_shown_in_full() -> None:
    full, said = Exposure.FULL, {column: "a/b:" * (size // 4) for column, size in CUT.items()}
    current = _collect(said, masker=Masker(full, True), exposure=full)
    assert _column(current, *CUT) == [tuple(said.values())]
    assert _section(current)["reason"] is None


def test_the_names_of_a_blocker_follow_the_same_rule_and_the_section_says_so_once() -> None:
    long = {"module": "a" * 64, "action": "b" * 64}
    current = _collect(_blocked(99, by=7) | long, answers={sql.SESSION_BY_SID: _users({"sid": 7} | long)})
    assert _column(current, "module", "action") == [(MASK, MASK)] * 2
    assert _section(current)["reason"] == CUT_NAMES


def test_metadata_only_does_not_say_that_a_name_was_withheld() -> None:
    current = _name("module", "a" * 64, Exposure.METADATA_ONLY)
    assert _column(current, "module") == [None]
    assert _section(current)["reason"] is None


@pytest.mark.parametrize(("exposure", "owner"), [(Exposure.METADATA_ONLY, MASK), (Exposure.FULL, "APP")])
def test_the_owner_of_an_object_has_the_exposure_of_the_schema_name(exposure: Exposure, owner: str) -> None:
    locks = {sql.CONTENDING_LOCKS: (LOCK_COLUMNS, [LOCK])}
    current = _collect(WAITING, answers=locks, masker=Masker(exposure, True), exposure=exposure)
    assert _column(current, "waitedObjectOwner", "waitedObjectName") == [(owner, "ORDERS")]
    assert [(lock["objectOwner"], lock["objectName"]) for lock in current.lock_waits] == [(owner, "ORDERS")]


# ---- locks ----------------------------------------------------------------------------------------------------------


def test_a_lock_on_a_table() -> None:
    current = _collect({}, answers={sql.CONTENDING_LOCKS: (LOCK_COLUMNS, [LOCK])})
    assert current.lock_waits == [
        {
            "sid": "99",
            "lockType": "TM",
            "heldMode": "ROW_EXCLUSIVE (SX)",
            "requestedMode": "NONE",
            "blockState": "BLOCKING_LOCAL",
            "secondsInMode": 60,
            "objectOwner": "APP",
            "objectName": "ORDERS",
            "id1": "71",
            "id2": "0",
        }
    ]


def test_the_id_of_another_lock_is_no_object() -> None:
    current = _collect({}, answers={sql.CONTENDING_LOCKS: (LOCK_COLUMNS, [(99, "TX", *LOCK[2:])])})
    assert [(lock["objectName"], lock["id1"]) for lock in current.lock_waits] == [(None, "71")]
    assert _asked(current, sql.OBJECT_BY_ID) == []


def test_the_modes_and_states_of_a_lock_have_names() -> None:
    locks = [(99, "TX", 1, 1, code, code, code, 1) for code in (None, 0, 1, 2, 3, 4, 5, 6, 7)]
    current = _collect({}, answers={sql.CONTENDING_LOCKS: (LOCK_COLUMNS, locks)})
    modes = [
        None,
        "NONE",
        "NULL",
        "ROW_SHARE (SS)",
        "ROW_EXCLUSIVE (SX)",
        "SHARE (S)",
        "SHARE_ROW_EXCLUSIVE (SSX)",
        "EXCLUSIVE (X)",
        "7",
    ]
    assert [lock["heldMode"] for lock in current.lock_waits] == modes
    assert [lock["requestedMode"] for lock in current.lock_waits] == modes
    assert [lock["blockState"] for lock in current.lock_waits][:5] == [
        None,
        "NOT_BLOCKING",
        "BLOCKING_LOCAL",
        "POTENTIAL_RAC_GLOBAL",
        "3",
    ]


# ---- what was not read ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limits", "kept"),
    [(RowLimits(max_sessions=1), (1, 2)), (RowLimits(max_locks=1), (2, 1))],
    ids=["sessions", "locks"],
)
def test_more_rows_than_the_limit_are_truncated(limits: RowLimits, kept: tuple[int, int]) -> None:
    current = _collect({}, {"sid": 98}, answers={sql.CONTENDING_LOCKS: (LOCK_COLUMNS, [LOCK, LOCK])}, limits=limits)
    assert (len(current.sessions), len(current.lock_waits)) == kept
    assert _section(current)["truncated"] is True


# ported: OracleInsightServiceTests.degradesGracefullyForTier1UserAndSkipsUserViewsWhenLoginDiffersFromCurrentSchema
@pytest.mark.parametrize(("code", "status", "granted"), [("ORA-00942", "SKIPPED", True), ("DPY-4024", "FAILED", False)])
def test_sessions_that_were_not_read(code: str, status: str, granted: bool) -> None:
    current = _collect(answers={sql.SESSIONS: oracle_error(code)})
    section = _section(current)
    assert section["status"] == status
    assert "SYS.V_$SESSION" in section["reason"]
    views = "SYS.V_$SESSION, SYS.V_$TRANSACTION, SYS.V_$STATNAME, SYS.V_$SESSTAT, SYS.V_$LOCK"
    assert (f"GRANT READ ON {views} TO" in str(section["hint"])) is granted
    assert [sent[0] for sent in current.conn.sent] == [sql.SESSIONS]


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        (
            "TRANSACTIONS",
            "SYS.V_$TRANSACTION is inaccessible; open transaction ages and undo blocks are unknown.",
        ),
        ("OPEN_CURSORS_STAT_ID", "SYS.V_$STATNAME is inaccessible; per-session open cursor counts are unknown."),
        ("SESSION_OPEN_CURSORS", "SYS.V_$SESSTAT is inaccessible; per-session open cursor counts are unknown."),
        ("CONTENDING_LOCKS", "SYS.V_$LOCK is inaccessible; enqueue lock modes (TX/TM) could not be read."),
        ("SESSION_BY_SID", "Object SYS.V_$SESSION is missing or inaccessible to the connected account."),
        ("OBJECT_BY_ID", "Object SYS.ALL_OBJECTS is missing or inaccessible to the connected account."),
    ],
)
def test_a_denied_view_beside_the_sessions_is_named(statement: str, reason: str) -> None:
    waiting = WAITING | (_blocked(99, by=7) if statement == "SESSION_BY_SID" else {})
    current = _collect(waiting, answers={getattr(sql, statement): oracle_error("ORA-00942")})
    assert _column(current, "sid") == ["99"]
    assert (_section(current)["status"], _section(current)["reason"]) == ("AVAILABLE", reason)


def test_two_views_that_timed_out_are_both_named() -> None:
    late = oracle_error("DPY-4024")
    current = _collect({}, answers={sql.TRANSACTIONS: late, sql.CONTENDING_LOCKS: late})
    timeout = "Time budget or statement timeout reached while reading SYS.V_${}; missing rows are unknown."
    assert _section(current)["reason"] == f"{timeout.format('TRANSACTION')} {timeout.format('LOCK')}"


def test_what_was_read_before_the_budget_ended_stays() -> None:
    current = _collect(_blocked(99, by=7), {"sid": 98}, budget=budget(free_looks=4))
    assert _column(current, "sid", "openCursors") == [("99", None), ("98", None)]
    assert "Time budget or statement timeout reached" in str(_section(current)["reason"])


def test_a_server_without_sessions_to_show() -> None:
    current = _collect()
    assert [sent[0] for sent in current.conn.sent][:1] == [sql.SESSIONS]
    assert (_section(current)["status"], current.sessions, current.lock_waits) == ("AVAILABLE", [], [])


def test_after_a_lost_connection_the_sessions_are_skipped() -> None:
    current = state()
    current.lost = True
    sessions.collect(current)
    assert (_section(current)["status"], current.conn.sent) == ("SKIPPED", [])
    assert _section(current)["reason"] == "Not queried after connection failure."
