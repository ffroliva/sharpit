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
    interrupted = "interrupted" in lane.gaps
    lane.detach()
    assert interrupted is False


@pytest.mark.usefixtures("recorded_audit_hook")
@pytest.mark.parametrize("how", ["pause", "switch off", "switch on"])
def test_a_sinks_sensor_off_for_a_while_stays_interrupted(how: str) -> None:
    # ported: SecuritySinksServiceTests.switchingTheSinkSensorLeavesAStickyCaptureGap
    lane = _attached_lane("processes" if how == "switch on" else "security-sinks")
    if how == "pause":
        lane.pause("security-sinks")
        lane.unpause("security-sinks")
    else:
        lane.switch("security-sinks", False)
        lane.switch("security-sinks", True)
    interrupted = "interrupted" in lane.gaps
    lane.detach()
    assert interrupted is True


def _run(lane: SensorLane) -> None:
    lane.request_started()
    lane.request_ended("0" * 16)


@pytest.mark.usefixtures("recorded_audit_hook")
@pytest.mark.parametrize(
    ("request_between", "interrupted"), [(False, False), (True, True)], ids=["no request", "a request"]
)
def test_a_lane_attached_again_missed_only_what_ran_between(request_between: bool, interrupted: bool) -> None:
    lane = _attached_lane("security-sinks", "processes", "files")
    _run(lane)
    lane.detach()
    if request_between:
        lane.request_missed()
    lane.attach()
    _run(lane)
    found = "interrupted" in lane.gaps
    lane.detach()
    assert found is interrupted


@pytest.mark.usefixtures("recorded_audit_hook")
@pytest.mark.parametrize("sensor", ["security-sinks", "processes", "files"])
@pytest.mark.parametrize("under_way", [False, True], ids=["started while off", "under way when switched off"])
def test_a_request_while_a_sensor_was_off_is_a_gap(sensor: str, under_way: bool) -> None:
    lane = _attached_lane("security-sinks", "processes", "files")
    if under_way:
        lane.request_started()
    lane.pause(sensor)
    if not under_way:
        lane.request_started()
    lane.unpause(sensor)
    lane.request_ended("0" * 16)
    found = "interrupted" in lane.gaps
    lane.detach()
    assert found is True


@pytest.mark.usefixtures("recorded_audit_hook")
def test_a_sensor_that_was_never_on_interrupts_nothing() -> None:
    lane = _attached_lane("security-sinks")
    _run(lane)
    found = lane.is_on("files"), "interrupted" in lane.gaps
    lane.detach()
    assert found == (False, False)
