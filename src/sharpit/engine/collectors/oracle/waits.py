"""The wait events of the ``oracle`` panel. The statement leaves out the idle wait class."""

from __future__ import annotations

from sharpit.engine.collectors.oracle import sql_objects as sql
from sharpit.engine.collectors.oracle.common import CONTAINER, INSTANCE, State
from sharpit.engine.collectors.oracle.values import counter, micros_to_millis, multiply_exact, ratio

_WINDOW = 100  # more than the report shows, so that a comparison with the next read finds its events again


def collect(state: State) -> None:
    if state.is_lost("waits"):
        return
    source, statement, scope = (
        ("SYS.V_$CON_SYSTEM_EVENT", sql.WAIT_EVENTS_CONTAINER, CONTAINER)
        if state.multitenant
        else ("SYS.V_$SYSTEM_EVENT", sql.WAIT_EVENTS_INSTANCE, INSTANCE)
    )
    outcome = state.query("waits", source, statement, {}, max(state.limits.max_waits, _WINDOW), scope)
    if outcome.rows is None:
        state.give_up("waits", outcome, source)
        return
    section = state.sections["waits"]
    section.truncated = section.truncated or len(outcome.rows.values) > state.limits.max_waits
    for row in outcome.rows.values:
        waits, waited = counter(row["total_waits"]), state.micros(row["time_waited_micro"])
        state.wait_events.append(
            {
                "waitClass": state.text(row["wait_class"]),
                "event": state.text(row["event"]),
                "scope": scope,
                "totalWaits": waits,
                "totalTimeouts": counter(row["total_timeouts"]),
                "timeWaitedMs": micros_to_millis(waited, True),
                "averageWaitMs": ratio(waited, multiply_exact(waits, 1000), 3),
                "deltaWaits": None,
                "deltaTimeWaitedMs": None,
            }
        )
