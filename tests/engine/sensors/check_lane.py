"""What the tests of the security checks share: a module with a chosen file, and one built sensor lane."""

from __future__ import annotations

import os
import sys
from types import ModuleType
from typing import Any

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors.allocator import TOOL_IDS
from sharpit.engine.sensors.lane import SensorLane
from sharpit.engine.sensors.sinks import checks

STDLIB = os.path.dirname(os.__file__)
PACKAGES = os.path.join(STDLIB, "site-packages")


def module_at(name: str, filename: str, source: str) -> ModuleType:
    module = ModuleType(name)
    exec(compile(source, filename, "exec"), module.__dict__)
    return module


class Lane:
    def __init__(self, lane: SensorLane, journal: RuntimeJournal, hooks: list[Any]) -> None:
        self.lane = lane
        self.journal = journal
        self.hooks = hooks

    def rows(self) -> list[dict[str, Any]]:
        return self.lane.rows.drain("security-sinks")

    def status(self, group: str = "weak-digests") -> checks.GroupStatus:
        return self.lane.check_groups()[group]


def tool_owners() -> list[str | None]:
    return [sys.monitoring.get_tool(i) for i in TOOL_IDS]
