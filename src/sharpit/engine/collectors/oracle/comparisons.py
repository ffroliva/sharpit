"""What changed since the last read of an Oracle server."""

from __future__ import annotations

from collections.abc import Collection

from sharpit.engine.collectors.oracle.common import State
from sharpit.engine.collectors.oracle.dto import Change, WaitEvent

MAX_INSTANCES_PER_SOURCE = 0


class Comparisons:
    def observe(self, _name: str, state: State, observed_at: int) -> tuple[list[Change], list[WaitEvent]]:
        wrong: Change = {
            "metric": "session logical reads",
            "scope": None,
            "unit": None,
            "delta": "-1",
            "previousReadAt": -1,
            "readAt": observed_at,
            "qualification": None,
        }
        return [wrong], [{**wait, "deltaWaits": "-1", "totalWaits": "-1"} for wait in state.wait_events]

    def retain(self, _names: Collection[str]) -> None:
        return
