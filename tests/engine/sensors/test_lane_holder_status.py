"""``SensorLane.holder_status``: the request-value holder's counters, or None while the setting is off."""

import pytest

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors.lane import SensorLane, build_lane


def test_holder_status_is_none_with_the_setting_off() -> None:
    lane = build_lane(("processes",), RuntimeJournal(), lambda p: p)
    assert lane is not None
    assert lane.holder_status() is None


def test_holder_status_returns_counts_with_the_setting_on() -> None:
    lane = build_lane(("processes",), RuntimeJournal(), lambda p: p, request_values=True)
    assert lane is not None
    status = lane.holder_status()
    assert status is not None
    assert status["requests"] == 0


def _attached_lane(*configured: str) -> SensorLane:
    lane = build_lane(configured, RuntimeJournal(), lambda p: p, request_values=True)
    assert lane is not None
    lane.attach()
    return lane


@pytest.mark.usefixtures("recorded_audit_hook")
def test_a_sinks_sensor_on_since_the_start_was_never_interrupted() -> None:
    lane = _attached_lane("security-sinks")
    lane.attach()
    lane.pause("files")
    lane.unpause("files")
    lane.switch("security-sinks", True)
    interrupted = lane.interrupted
    lane.detach()
    assert interrupted is False


@pytest.mark.usefixtures("recorded_audit_hook")
@pytest.mark.parametrize("how", ["pause", "switch off", "switch on", "detach"])
def test_a_sinks_sensor_off_for_a_while_stays_interrupted(how: str) -> None:
    # ported: SecuritySinksServiceTests.switchingTheSinkSensorLeavesAStickyCaptureGap
    lane = _attached_lane("processes" if how == "switch on" else "security-sinks")
    if how == "pause":
        lane.pause("security-sinks")
        lane.unpause("security-sinks")
    elif how == "detach":
        lane.detach()
        lane.attach()
    else:
        lane.switch("security-sinks", False)
        lane.switch("security-sinks", True)
    interrupted = lane.interrupted
    lane.detach()
    assert interrupted is True
