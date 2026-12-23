from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from tests.engine.sensors.check_lane import Lane, tool_owners

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors.audit import AuditHub
from sharpit.engine.sensors.lane import build_lane
from sharpit.engine.sensors.sinks import checks
from sharpit.engine.sensors.sinks.checks import GroupSpec


@pytest.fixture
def build(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Lane]]:
    if tool_owners() != [None, None]:
        pytest.skip("tool ids 3 and 4 are occupied")
    made: list[Lane] = []

    def _build(
        *groups: GroupSpec, configured: tuple[str, ...] = ("security-sinks",), request_values: bool = False
    ) -> Lane:
        monkeypatch.setattr(checks, "CHECK_GROUPS", groups)
        journal, hooks = RuntimeJournal(), []
        audit = AuditHub(add_hook=hooks.append)
        lane = build_lane(
            configured, journal, lambda path: path, audit=audit, request_values=request_values, context_id="app"
        )
        assert lane is not None
        made.append(Lane(lane, journal, hooks))
        lane.attach()
        return made[-1]

    yield _build
    for lane in made:
        lane.lane.detach()
    assert tool_owners() == [None, None]
