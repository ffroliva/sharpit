"""The wait events. ``LOCK`` is the row of BootUI's ``FakeOracleServer``. The other rows are constructed for one
rule each; no server answered here."""

from __future__ import annotations

from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, oracle_error, state

from sharpit.engine.collectors.oracle import sql_objects as sql
from sharpit.engine.collectors.oracle import waits
from sharpit.engine.collectors.oracle.common import State, data_source
from sharpit.engine.collectors.oracle.limits import RowLimits

COLUMNS = ("WAIT_CLASS", "EVENT", "TOTAL_WAITS", "TOTAL_TIMEOUTS", "TIME_WAITED_MICRO")
LOCK = ("Application", "enq: TX - row lock contention", 5, 0, 250000)


def _collect(*rows: tuple[Any, ...], timed: bool | None = True, **options: Any) -> State:
    answers = dict.fromkeys((sql.WAIT_EVENTS_CONTAINER, sql.WAIT_EVENTS_INSTANCE), (COLUMNS, rows))
    current = state(FakeOracleConnection(answers), **options)
    current.timed = timed
    waits.collect(current)
    return current


def _section(current: State) -> dict[str, Any]:
    return next(dict(section) for section in data_source(current)["sections"] if section["id"] == "waits")


# ported: OracleInsightServiceTests.collectsPrivilegedSectionsComputesDeltasAndRedactsStatementLiterals
def test_a_wait_event_of_the_container() -> None:
    current = _collect(LOCK)
    assert [sent[0] for sent in current.conn.sent] == [sql.WAIT_EVENTS_CONTAINER]
    assert current.wait_events == [
        {
            "waitClass": "Application",
            "event": "enq: TX - row lock contention",
            "scope": "CONTAINER",
            "totalWaits": "5",
            "totalTimeouts": "0",
            "timeWaitedMs": 250.0,
            "averageWaitMs": 50.0,
            "deltaWaits": None,
            "deltaTimeWaitedMs": None,
        }
    ]


def test_a_database_without_containers_is_asked_for_the_waits_of_the_instance() -> None:
    current = _collect(LOCK, context={"con_id": "0"})
    assert [sent[0] for sent in current.conn.sent] == [sql.WAIT_EVENTS_INSTANCE]
    assert current.wait_events[0]["scope"] == "INSTANCE"


@pytest.mark.parametrize("statement", ["WAIT_EVENTS_CONTAINER", "WAIT_EVENTS_INSTANCE"])
def test_the_idle_wait_class_is_left_out_by_the_statement(statement: str) -> None:
    current = _collect(LOCK, context={"con_id": "3" if statement.endswith("CONTAINER") else "0"})
    assert [sent[0] for sent in current.conn.sent] == [getattr(sql, statement)]
    assert "UPPER(wait_class) <> 'IDLE'" in current.conn.sent[0][0]


@pytest.mark.parametrize(
    ("timed", "micros", "times"),
    [
        (True, 0, (0.0, 0.0)),
        (None, 0, (None, None)),
        (None, 10_000, (10.0, 2.0)),
        (False, 10_000, (None, None)),
        (True, None, (None, None)),
    ],
)
def test_a_time_that_was_not_measured_is_unknown(
    timed: bool | None, micros: int | None, times: tuple[Any, Any]
) -> None:
    event = _collect((*LOCK[:4], micros), timed=timed).wait_events[0]
    shown = (event["timeWaitedMs"], event["averageWaitMs"])
    assert shown == times
    assert event["totalWaits"] == "5"


@pytest.mark.parametrize(("waited", "average"), [(1, None), (3, 0.333)])
def test_the_average_is_rounded_and_needs_a_wait(waited: int, average: float | None) -> None:
    count = 3 if average else 0
    assert _collect(("Other", "x", count, 0, 1000 if average else waited)).wait_events[0]["averageWaitMs"] == average


def test_more_events_than_the_report_shows_are_truncated_but_kept_for_a_comparison() -> None:
    current = _collect(*[LOCK] * 3, limits=RowLimits(max_waits=2))
    assert (_section(current)["truncated"], len(current.wait_events)) == (True, 3)
    assert len(data_source(current)["waitEvents"]) == 2
    assert current.conn.sent[0][1] == {"cap": 101}


def test_as_many_events_as_the_report_shows_are_not_truncated() -> None:
    assert _section(_collect(*[LOCK] * 2, limits=RowLimits(max_waits=2)))["truncated"] is False


@pytest.mark.parametrize(("code", "status", "granted"), [("ORA-00942", "SKIPPED", True), ("DPY-4024", "FAILED", False)])
def test_waits_that_were_not_read(code: str, status: str, granted: bool) -> None:
    current = state(FakeOracleConnection({sql.WAIT_EVENTS_CONTAINER: oracle_error(code)}))
    waits.collect(current)
    section = _section(current)
    assert section["status"] == status
    assert "SYS.V_$CON_SYSTEM_EVENT" in section["reason"]
    assert ("GRANT READ ON SYS.V_$CON_SYSTEM_EVENT TO" in str(section["hint"])) is granted


def test_after_a_lost_connection_the_waits_are_skipped() -> None:
    current = state()
    current.lost = True
    waits.collect(current)
    assert (_section(current)["status"], current.conn.sent) == ("SKIPPED", [])
    assert _section(current)["reason"] == "Not queried after connection failure."
