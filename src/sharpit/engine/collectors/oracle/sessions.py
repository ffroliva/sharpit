"""The sessions of the ``oracle`` panel and the locks that some of them wait for."""

from __future__ import annotations

from sharpit.engine.collectors.oracle import sql_sessions as sql
from sharpit.engine.collectors.oracle.common import CONTAINER, SCHEMA, State
from sharpit.engine.collectors.oracle.dto import Session
from sharpit.engine.collectors.oracle.queries import Row
from sharpit.engine.collectors.oracle.values import (
    client_exposed,
    counter,
    integer,
    micros_to_millis,
    optional_exposed,
    withheld,
)
from sharpit.engine.masking import MASK

_MAX_OBJECTS = 25
_MAX_BLOCKERS = 10
_SESSION = "SYS.V_$SESSION"
_TRANSACTION = "SYS.V_$TRANSACTION"
_STATNAME = "SYS.V_$STATNAME"
_SESSTAT = "SYS.V_$SESSTAT"
_LOCK = "SYS.V_$LOCK"
_NO_TRANSACTIONS = f"{_TRANSACTION} is inaccessible; open transaction ages and undo blocks are unknown."
_NO_AGES = (
    "Transaction ages are unknown: TIME_AT_DBTIMEZONE, SYSDATE_AT_DBTIMEZONE or FIXED_DATE gives SYSDATE another time "
    "than START_DATE, or these parameters could not be read."
)
_CUT_NAMES = (
    "A name of a client that is about as long as its column is withheld: the server may have cut it, and a secret "
    "without its end is not recognised."
)
_NO_CURSORS = "is inaccessible; per-session open cursor counts are unknown."
_NO_LOCKS = f"{_LOCK} is inaccessible; enqueue lock modes (TX/TM) could not be read."
_MORE_OBJECTS = f"Only {_MAX_OBJECTS} objects are looked up by their id; the names of the others are unknown."
_BLOCKER_GONE = "A session that blocks another was not found; it may have ended or run in another container."
_BLOCKER = ("blocking_instance", "blocking_session", "final_blocking_instance", "final_blocking_session")
_LOCK_MODES = {
    "0": "NONE",
    "1": "NULL",
    "2": "ROW_SHARE (SS)",
    "3": "ROW_EXCLUSIVE (SX)",
    "4": "SHARE (S)",
    "5": "SHARE_ROW_EXCLUSIVE (SSX)",
    "6": "EXCLUSIVE (X)",
}
_BLOCK_STATES = {"0": "NOT_BLOCKING", "1": "BLOCKING_LOCAL", "2": "POTENTIAL_RAC_GLOBAL"}


def collect(state: State) -> None:
    if state.is_lost("sessions"):
        return
    outcome = state.query("sessions", _SESSION, sql.SESSIONS, {}, state.limits.max_sessions, CONTAINER)
    if outcome.rows is None:
        state.give_up("sessions", outcome, _SESSION, _TRANSACTION, _STATNAME, _SESSTAT, _LOCK)
        return
    rows = [*outcome.rows.values, *_missing_blockers(state, outcome.rows.values)]
    transactions, cursors, objects = _transactions(state), _open_cursors(state), _Objects(state)
    for row in rows:
        transaction = transactions.get(_address(row["taddr"]) or "")
        state.sessions.append(_session(state, row, transaction, cursors, objects))
    _locks(state, objects)


def _missing_blockers(state: State, rows: list[Row]) -> list[Row]:
    """The sessions of this instance that block one of ``rows`` and are not among them."""
    present = {counter(row["sid"]) for row in rows}
    missing: dict[str, None] = {}  # in the order of the rows
    for row in rows:
        sid, instance = counter(row["blocking_session"]), counter(row["blocking_instance"])
        here = instance in (None, state.instance_number)
        if _is(row["blocking_session_status"], "VALID") and here and sid is not None and sid not in present:
            missing[sid] = None
    if len(missing) > _MAX_BLOCKERS:
        state.sections["sessions"].truncated = True
    found: list[Row] = []
    for sid in list(missing)[:_MAX_BLOCKERS]:
        blocker = state.rows("sessions", _SESSION, sql.SESSION_BY_SID, {"sid": int(sid)}, 1, CONTAINER)
        if blocker is not None:
            found += blocker.values
            if not blocker.values and blocker.reason is None:
                state.sections["sessions"].reason(_BLOCKER_GONE)
    return found


def _beside(state: State, source: str, statement: str, binds: Row, cap: int, denied: str) -> list[Row]:
    """The rows of a view that adds to the sessions; without them the section says what is unknown."""
    outcome = state.query("sessions", source, statement, binds, cap, CONTAINER)
    if outcome.rows is not None:
        return outcome.rows.values
    state.sections["sessions"].reason(denied if outcome.denied else outcome.reason)
    return []


def _transactions(state: State) -> dict[str, Row]:
    cap = state.limits.max_sessions
    rows = _beside(state, _TRANSACTION, sql.TRANSACTIONS, {}, cap, _NO_TRANSACTIONS)
    if rows and not state.one_clock:
        state.sections["sessions"].reason(_NO_AGES)
        rows = [row | {"age_seconds": None} for row in rows]
    return {address: row for row in rows if (address := _address(row["addr"])) is not None}


def _address(value: object) -> str | None:
    """An address in hexadecimal: python-oracledb returns a RAW column as bytes, and TADDR may be text."""
    text = value.hex() if isinstance(value, bytes) else str(value or "").strip()
    return text.upper() or None


def _open_cursors(state: State) -> dict[str, str | None]:
    found = _beside(state, _STATNAME, sql.OPEN_CURSORS_STAT_ID, {}, 1, f"{_STATNAME} {_NO_CURSORS}")
    statistic = integer(found[0]["stat_id"]) if found else None
    if statistic is None:
        return {}
    binds, cap = {"stat_id": statistic}, max(state.limits.max_sessions, 200)
    rows = _beside(state, _SESSTAT, sql.SESSION_OPEN_CURSORS, binds, cap, f"{_SESSTAT} {_NO_CURSORS}")
    return {sid: counter(row["open_cursors"]) for row in rows if (sid := counter(row["sid"])) is not None}


class _Objects:
    """The names of the objects that sessions wait for and locks hold, each looked up once."""

    def __init__(self, state: State) -> None:
        self.state = state
        self.known: dict[int, tuple[str | None, str | None]] = {}

    def find(self, object_id: object) -> tuple[str | None, str | None]:
        """Its owner and its name; an id that is not above zero is no object."""
        key = integer(object_id)
        if not key:
            return None, None
        if key not in self.known:
            if len(self.known) >= _MAX_OBJECTS:
                self.state.sections["sessions"].reason(_MORE_OBJECTS)
                return None, None
            self.known[key] = self._read(key)
        return self.known[key]

    def _read(self, key: int) -> tuple[str | None, str | None]:
        state = self.state
        rows = state.rows("sessions", "SYS.ALL_OBJECTS", sql.OBJECT_BY_ID, {"object_id": key}, 1, SCHEMA)
        for row in rows.values if rows else ():
            if name := state.text(row["object_name"]):
                part = state.text(row["subobject_name"])
                return state.exposed("oracle.schema", row["owner"]), f"{name} ({part})" if part else name
        return None, None


def _is(value: object, *names: str) -> bool:
    return str(value).strip().upper() in names


def _session(
    state: State, row: Row, transaction: Row | None, cursors: dict[str, str | None], objects: _Objects
) -> Session:
    sid, used = counter(row["sid"]), transaction or {}
    waiting = _is(row["state"], "WAITING")
    blocked = _is(row["blocking_session_status"], "VALID", "GLOBAL")
    blocker = {name: counter(row[name]) for name in _BLOCKER} if blocked else {}
    owner, name = objects.find(row["row_wait_obj#"]) if waiting else (None, None)
    opened = "OPEN" if _address(row["taddr"]) else None
    return {
        "sid": sid,
        "serialNumber": counter(row["serial#"]),
        "bootUiProbe": sid is not None and sid == counter(state.context.get("sid")),
        "username": state.exposed("oracle.session.user", row["username"]),
        "schemaName": state.exposed("oracle.session.schema", row["schemaname"]),
        "status": state.text(row["status"]),
        "state": state.text(row["state"]),
        "waitClass": state.text(row["wait_class"]) if waiting else "On CPU / idle",
        "event": state.text(row["event"]) if waiting else None,
        "waitTimeMs": micros_to_millis(state.micros(row["wait_time_micro"]), waiting),
        "lastCallSeconds": integer(row["last_call_et"]),
        "sqlId": state.text(row["sql_id"]),
        "module": _client(state, row, "module"),
        "action": _client(state, row, "action"),
        "clientIdentifier": _client(state, row, "client_identifier"),
        "program": _client(state, row, "program"),
        "machine": _client(state, row, "machine"),
        "serviceName": state.exposed("oracle.session.service", row["service_name"]),
        "openCursors": cursors.get(sid or ""),
        "transactionStatus": state.text(used["status"]) if transaction else opened,
        "transactionAgeSeconds": integer(used.get("age_seconds")),
        "undoBlocks": counter(used.get("used_ublk")),
        "undoRecords": counter(used.get("used_urec")),
        "blockingStatus": state.text(row["blocking_session_status"]) if blocked else None,
        "blockingInstance": blocker.get("blocking_instance"),
        "blockingSid": blocker.get("blocking_session"),
        "finalBlockingInstance": blocker.get("final_blocking_instance"),
        "finalBlockingSid": blocker.get("final_blocking_session"),
        "waitedObjectOwner": owner,
        "waitedObjectName": name,
    }


def _client(state: State, row: Row, column: str) -> str | None:
    """What a client says of itself. The module, the action and the client identifier are often a user's id:
    METADATA_ONLY does not say that there is one."""
    key, value = f"oracle.session.{column}", row[column]
    if withheld(column, value, state.exposure):
        state.sections["sessions"].reason(_CUT_NAMES)
        return MASK
    if column == "machine":
        return state.exposed(key, value)
    if column == "program":
        return client_exposed(key, value, state.masker, state.exposure, program=True)
    return optional_exposed(key, value, state.masker, state.exposure)


def _named(names: dict[str, str], value: object) -> str | None:
    code = counter(value)
    return None if code is None else names.get(code, code)


def _locks(state: State, objects: _Objects) -> None:
    for row in _beside(state, _LOCK, sql.CONTENDING_LOCKS, {}, state.limits.max_locks, _NO_LOCKS):
        owner, name = objects.find(row["id1"]) if _is(row["lock_type"], "TM") else (None, None)
        state.lock_waits.append(
            {
                "sid": counter(row["sid"]),
                "lockType": state.text(row["lock_type"]),
                "heldMode": _named(_LOCK_MODES, row["lmode"]),
                "requestedMode": _named(_LOCK_MODES, row["request"]),
                "blockState": _named(_BLOCK_STATES, row["block"]),
                "secondsInMode": integer(row["ctime"]),
                "objectOwner": owner,
                "objectName": name,
                "id1": counter(row["id1"]),
                "id2": counter(row["id2"]),
            }
        )
