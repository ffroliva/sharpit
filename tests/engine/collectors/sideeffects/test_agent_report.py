from __future__ import annotations

import json
import time
from collections import Counter
from types import SimpleNamespace

import pytest

from sharpit.engine.collectors.sideeffects.agent_report import (
    LIMITATION_AGENT_OMITTED,
    LIMITATION_FILES,
    LIMITATION_NETWORK,
    LIMITATION_VALUES,
    REQUEST_VALUE_KEYS,
    agent_limitations,
)
from sharpit.engine.collectors.sideeffects.service import SideEffectsService
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.mcp import PROMPTS
from sharpit.engine.sensors.floor import SIDE_EFFECTS_LIMITATIONS
from sharpit.engine.sensors.rows import SensorRows

REQUEST = "0123456789abcdef"
SEEDED = "cnry7Q4x"
SECRET_NAME = "AKIAIOSFODNN7EXAMPLE"
RAW_HASH, REDACTED_HASH = 8_675_309_123, 5_550_100_987
_ROUTES: dict[str, str] = {}


def _service(exposure: Exposure = Exposure.MASKED) -> tuple[SideEffectsService, SensorRows]:
    _ROUTES.clear()
    rows = SensorRows()
    capture = SimpleNamespace(
        sensors=SimpleNamespace(
            rows=rows,
            is_on=lambda _name: True,
            holder_status=lambda: None,
            check_groups=dict,
            text_sinks=tuple,
            not_recorded=tuple,
            gaps=Counter(),
        ),
        journal=SimpleNamespace(request_routes=lambda ids: {key: _ROUTES[key] for key in ids if key in _ROUTES}),
    )
    return SideEffectsService(capture, Masker(exposure=exposure, mask_secrets=True), ready_at=lambda: None), rows


def _append(rows: SensorRows, source: str, **values: object) -> None:
    request_id = values.get("requestId")
    route = values.get("route")
    if isinstance(request_id, str) and isinstance(route, str):
        _ROUTES[request_id] = route
    rows.append({"source": source, "at": 1_000_000, "callSite": "app:run", **values})


def _process(rows: SensorRows, target: str, **values: object) -> None:
    _append(rows, "processes", kind="process", target=target, route="GET /reports", requestId=REQUEST, **values)


def _sink(rows: SensorRows, **values: object) -> None:
    fields: dict[str, object] = {
        "kind": "file-path",
        "target": "./reports/{name}.csv",
        "parameter": "name",
        "rawHash": RAW_HASH,
        "redactedHash": REDACTED_HASH,
        "requestId": REQUEST,
        "route": "GET /reports",
    }
    _append(rows, "security-sinks", **{**fields, **values})


def _no_echo(report: dict[str, object]) -> str:
    """The report as text without the agent's own query and the line that quotes it."""
    shown = {key: value for key, value in report.items() if key != "query"}
    limitations = [line for line in report["limitations"] if not line.startswith("No row matched")]  # type: ignore[attr-defined]
    return json.dumps({**shown, "limitations": limitations})


def test_the_agent_report_filters_rows_and_clear_recording_drops_them() -> None:
    # ported: SideEffectsServiceTests.theAgentReportFiltersRowsAndClearRecordingDropsThem
    service, rows = _service()
    _process(rows, "git")
    _process(rows, "convert")

    everything = service.agent_report(None, None)
    git = service.agent_report("git", None)
    by_sensor = service.agent_report("processes", 1)

    assert everything["matched"] == 2
    assert [row["target"] for row in git["rows"]] == ["git"]
    assert len(by_sensor["rows"]) == 1
    assert by_sensor["omitted"] == 1
    assert [sensor["id"] for sensor in by_sensor["sensors"]] == [item["id"] for item in service.report()["sensors"]]
    assert all(REQUEST in row["exemplarRequestIds"] for row in everything["rows"])
    assert service.agent_report(REQUEST, None)["matched"] == 2
    assert service.agent_report("00000000deadbeef", None)["matched"] == 0

    service.clear_recording()

    assert service.sensor("processes", None, None)["rows"] == []
    assert any(line.startswith("The recording was cleared") for line in service.limitations(cleared=True))
    time.sleep(0.3)  # the pending rows read their routes at most every 250 ms
    _process(rows, "git", at=time.time_ns() // 1_000_000)
    assert [row["target"] for row in service.sensor("processes", None, None)["rows"]] == ["git"]


def test_the_report_keys_follow_the_dto_order_and_no_match_says_so() -> None:
    service, _rows = _service()
    report = service.agent_report("  nothing  ", None)
    assert list(report) == [
        "available",
        "unavailableReason",
        "query",
        "sensors",
        "matched",
        "rows",
        "omitted",
        "limitations",
        *REQUEST_VALUE_KEYS,
    ]
    assert report["query"] == "nothing"
    assert 'No row matched "nothing": call get_side_effects without a query to list them.' in report["limitations"]
    asked = service.agent_report(REQUEST.upper(), None)
    assert asked["limitations"][-1].endswith("among their exemplar requests, at most three each.")


def test_agents_get_the_fixed_limitations_of_the_sensors_they_see_and_every_run_specific_one() -> None:
    # ported: SideEffectsServiceTests.agentsGetTheFixedLimitationsOfTheSensorsTheySeeAndEveryRunSpecificOne
    scope = SIDE_EFFECTS_LIMITATIONS[0]
    attribution = "A row is attributed to its request's route as HTTP Exchanges names it."
    specific = "3 operations are counted in an Other row: a sensor keeps at most 500 rows and the run 2000."
    lines = [scope, LIMITATION_VALUES, LIMITATION_NETWORK, LIMITATION_FILES, attribution, specific]

    assert agent_limitations(lines, {"network"}) == [scope, LIMITATION_NETWORK, attribution, specific] + [
        LIMITATION_AGENT_OMITTED
    ]
    files = agent_limitations(lines, {"files"})
    assert LIMITATION_VALUES in files
    assert LIMITATION_FILES in files
    assert LIMITATION_NETWORK not in files
    assert agent_limitations([scope], set()) == [scope]


def test_request_input_in_sink_is_a_check_to_perform_and_its_sensor_is_opt_in() -> None:
    # ported: McpGuidanceTests.requestInputInSinkIsACheckToPerformAndItsSensorIsOptIn
    prompts = {prompt.name: prompt.text for prompt in PROMPTS}
    diagnose, assessment = prompts["diagnose_runtime_issue"], prompts["assess_application"]
    assert "does not record code-path or request-input-in-sink" not in diagnose
    assert "security-sinks row (request-input-in-sink)" in diagnose
    assert "check to perform, never a vulnerability verdict" in diagnose
    assert "SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true" in diagnose
    assert "seen in one request so far" in diagnose
    assert "unavailable rather than clean" in diagnose
    assert "security-sinks sensor is opt-in" in assessment
    assert "SHARPIT_AGENT_SENSORS lists security-sinks" in assessment
    assert "SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true" in assessment
    assert "unavailable rather than clean" in assessment


@pytest.mark.parametrize("seeded", [SEEDED, SEEDED.upper(), SEEDED[2:6]], ids=["raw", "upper", "substring"])
def test_a_query_holding_the_seeded_value_matches_no_row(seeded: str) -> None:
    service, rows = _service()
    _sink(rows)
    _sink(rows, requestId="fedcba9876543210", rawHash=RAW_HASH + 1)

    assert service.agent_report(None, None)["matched"] == 1
    report = service.agent_report(seeded, None)

    assert report["matched"] == 0
    assert report["rows"] == []
    assert SEEDED not in _no_echo(service.agent_report(None, None))


@pytest.mark.parametrize(
    "query",
    [str(RAW_HASH), str(REDACTED_HASH), "Check that it is validated", "reached this file path unchanged"],
    ids=["raw-hash", "redacted-hash", "detail", "detail-phrase"],
)
def test_matching_never_reads_a_hash_or_the_detail(query: str) -> None:
    service, rows = _service()
    _sink(rows)
    _sink(rows, requestId="fedcba9876543210", rawHash=RAW_HASH + 1)
    assert service.agent_report(None, None)["matched"] == 1
    assert "Check that it is validated" in service.agent_report(None, None)["rows"][0]["detail"]

    assert service.agent_report(query, None)["matched"] == 0


def test_a_query_by_parameter_name_finds_its_row() -> None:
    service, rows = _service()
    _sink(rows, parameter="page_size", target="./reports/{page_size}.csv")
    _sink(rows, requestId="fedcba9876543210", parameter="page_size", target="./reports/{page_size}.csv", rawHash=1)

    report = service.agent_report("PAGE_SIZE", None)

    assert report["matched"] == 1
    assert report["rows"][0]["parameter"] == "page_size"


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.METADATA_ONLY, Exposure.FULL], ids=lambda e: e.name)
def test_a_query_holding_a_masked_parameter_name_or_segment_matches_no_row(exposure: Exposure) -> None:
    service, rows = _service(exposure)
    _sink(rows, parameter=SECRET_NAME, target=f"./reports/{{{SECRET_NAME}}}.csv")
    _sink(
        rows, requestId="fedcba9876543210", parameter=SECRET_NAME, target=f"./reports/{{{SECRET_NAME}}}.csv", rawHash=1
    )
    _append(rows, "files", kind="write", target=f"/srv/{SECRET_NAME}/report.csv", location="/srv", origin="application")

    shown = service.agent_report(None, None)

    assert shown["matched"] == 2
    assert SECRET_NAME not in _no_echo(shown)
    assert service.agent_report(SECRET_NAME, None)["matched"] == 0
    assert service.agent_report(SECRET_NAME.lower(), None)["matched"] == 0
    assert service.agent_report(SECRET_NAME[4:12], None)["matched"] == 0


def test_the_limit_is_clamped_and_a_negative_one_takes_the_default() -> None:
    service, rows = _service()
    for index in range(25):
        _process(rows, f"tool-{index}")

    assert len(service.agent_report(None, None)["rows"]) == 20
    assert len(service.agent_report(None, -1)["rows"]) == 20
    assert len(service.agent_report(None, 0)["rows"]) == 20
    assert len(service.agent_report(None, 3)["rows"]) == 3
    assert service.agent_report(None, 3)["omitted"] == 22
    assert len(service.agent_report(None, 10_000)["rows"]) == 25


def test_rows_are_listed_by_count_plus_completed_descending() -> None:
    service, rows = _service()
    _process(rows, "once")
    for _ in range(3):
        _process(rows, "often")

    assert [row["target"] for row in service.agent_report(None, None)["rows"]] == ["often", "once"]


def test_a_sensor_id_lists_that_sensor_and_names_it_in_the_limitations() -> None:
    service, rows = _service()
    _process(rows, "git")
    _append(rows, "files", kind="write", target="/srv/out.csv", location="/srv", origin="application")

    by_files = service.agent_report("files", None)
    by_network = service.agent_report("network", None)

    assert {row["sensor"] for row in by_files["rows"]} == {"files"}
    assert LIMITATION_FILES in by_files["limitations"]
    assert LIMITATION_NETWORK in by_network["limitations"]
    assert by_network["matched"] == 0


def test_without_the_lane_the_agent_report_is_unavailable_with_its_reason() -> None:
    report = SideEffectsService(None).agent_report("git", None)
    assert report["available"] is False
    assert report["unavailableReason"].startswith("Requires the sharpit agent:")
    assert report["rows"] == []
    assert report["matched"] == 0


_COUNTERS = ("valuesTooLong", "late", "errors", "sqlite3", "a reason of a later version")


def _matching_service(
    status: Counter[str], *, on: bool = True, not_recorded: tuple[str, ...] = ()
) -> tuple[SideEffectsService, SensorRows]:
    service, rows = _service()
    lane = service.capture.sensors
    lane.holder_status = lambda: Counter(status)
    lane.is_on = lambda _name: on
    lane.gaps = status
    lane.not_recorded = lambda: not_recorded
    return service, rows


def _status(**counts: int) -> Counter[str]:
    return Counter({"requests": 1, "values": 3, "checks": 5, "sqlChecks": 4, **counts})


def _values(report: dict[str, object]) -> list[object]:
    """BootUI's five figures."""
    return [report[key] for key in REQUEST_VALUE_KEYS if key != "requestsWithValues"][:5]


def test_agent_report_defaults_when_unavailable() -> None:
    # adapted from: SideEffectsAgentReport's short constructor (:53-63)
    assert _values(SideEffectsService(None).agent_report(None, None)) == [None, 0, -1, -1, -1]


@pytest.mark.parametrize("service", [SideEffectsService(None), _service()[0]], ids=["no lane", "matching off"])
def test_what_sharpit_adds_is_unknown_never_zero(service: SideEffectsService) -> None:
    report = service.agent_report(None, None)
    assert report["requestValueSqlChecks"] == -1
    assert report["requestValuesTooShort"] == -1
    assert report["requestsWithValues"] == -1
    assert report["requestValueGaps"] is None


def test_the_report_states_the_statements_compared_and_the_short_values() -> None:
    service, _rows = _matching_service(_status(valuesTooShort=2))
    report = service.agent_report(None, None)
    assert report["requestValueSqlChecks"] == 4
    assert report["requestValuesTooShort"] == 2
    assert report["requestsWithValues"] == 1
    assert report["requestValueGaps"] == {}


def test_what_is_not_recorded_now_joins_the_ledger_without_being_counted_twice() -> None:
    service, _rows = _matching_service(_status(expired=3, sqlite3=2), not_recorded=("sqlite3", "psycopg"))
    for _ in range(2):  # a read changes nothing
        gaps = service.agent_report(None, None)["requestValueGaps"]
        assert gaps == {"expired": 3, "sqlite3": 2, "psycopg": 1}


def test_with_matching_off_the_counts_are_unknown_never_zero() -> None:
    # adapted from: SideEffectsService.holderCount (:1211-1221)
    service, _rows = _service()
    assert _values(service.agent_report(None, None)) == [False, 0, -1, -1, -1]


def test_the_report_states_matching_its_values_and_its_checks() -> None:
    # ported: SecuritySinksServiceTests.theAgentReportStatesRequestValueMatchingAndUnconfirmedMatchesAsFields
    service, rows = _matching_service(_status())
    _sink(rows, numeric=True)
    assert _values(service.agent_report(None, None)) == [True, 1, 3, 0, 5]
    assert service.store is not None
    assert service.store.pending is not None
    service.store.pending._last_read = 0  # the routes are read at most every 250 ms
    _sink(rows, numeric=True, requestId="fedcba9876543210", rawHash=RAW_HASH + 1)
    assert _values(service.agent_report(None, None)) == [True, 0, 3, 0, 5]


def test_a_sensor_switched_off_matches_nothing() -> None:
    service, _rows = _matching_service(_status(), on=False)
    assert service.agent_report(None, None)["requestValueMatching"] is False


_NOTHING_YET = {"requests": 0, "values": 0, "checks": 0, "sqlChecks": 0}


def test_figures_no_sensor_could_measure_are_unknown_never_zero() -> None:
    # adapted from: SideEffectsService.agentReport (:1171-1207), which reads zeros from a holder nothing ever used
    service, _rows = _matching_service(_status(**_NOTHING_YET), on=False, not_recorded=("sqlite3",))
    assert _values(service.agent_report(None, None)) == [False, 0, -1, -1, -1]


def test_figures_a_sensor_measured_without_finding_anything_are_zero() -> None:
    service, _rows = _matching_service(_status(**_NOTHING_YET))
    assert _values(service.agent_report(None, None)) == [True, 0, 0, 0, 0]


def test_figures_a_sensor_measured_before_it_was_switched_off_are_kept_with_the_gap() -> None:
    service, _rows = _matching_service(_status(interrupted=1), on=False)
    assert _values(service.agent_report(None, None)) == [False, 0, 3, 1, 5]


def test_figures_read_while_the_sensor_is_being_switched_off_are_kept() -> None:
    service, _rows = _matching_service(_status(), on=False)  # off already, the interruption not noted yet
    assert _values(service.agent_report(None, None)) == [False, 0, 3, 0, 5]


@pytest.mark.parametrize("counter", _COUNTERS)
def test_every_gap_in_matching_counts_as_a_skipped_check(counter: str) -> None:
    # ported: SecuritySinksServiceTests.theAgentReportCountsTruncatedChecksAndExcludedValuesAsIncomplete
    service, _rows = _matching_service(_status(**{counter: 2}))
    report = service.agent_report(None, None)
    assert report["requestValueChecksSkipped"] == 2
    assert report["requestValueGaps"] == {counter: 2}


def test_a_match_the_ring_or_the_waiting_list_dropped_counts_as_a_skipped_check() -> None:
    service, rows = _matching_service(_status())
    rows.count_dropped("security-sinks")
    assert service.store is not None
    assert service.store.pending is not None
    service.store.pending.dropped_by_sensor["security-sinks"] = 1
    assert service.agent_report(None, None)["requestValueChecksSkipped"] == 2


def test_a_sink_that_is_off_leaves_the_skipped_checks_unknown() -> None:
    service, _rows = _matching_service(_status(sinksOff=1, unread=2))
    assert service.agent_report(None, None)["requestValueChecksSkipped"] == -1


def test_clearing_the_recording_leaves_a_gap() -> None:
    # ported: SecuritySinksServiceTests.clearingRecordedOrPendingSinkMatchesCannotRestoreCompleteCapture
    service, rows = _matching_service(_status())
    _sink(rows, numeric=True)
    service.clear_recording()
    assert _values(service.agent_report(None, None)) == [True, 0, 3, 1, 5]


@pytest.mark.parametrize("trigger", ["clear", "pause-files"])
def test_clearing_or_pausing_other_sensors_never_flips_never_enabled_sinks_to_measured(trigger: str) -> None:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
    from sharpit.engine.sensors.audit import AuditHub
    from sharpit.engine.sensors.lane import build_lane

    sampler = RequestSampler(SamplingSettings(1, 1, 0))
    journal = RuntimeJournal(masker=Masker(exposure=Exposure.MASKED, mask_secrets=True), sampler=sampler)
    for _ in range(10):
        sampler.sample("GET", "/a")
    assert sampler.unsampled > 0
    lane = build_lane(
        ("processes", "files"),
        journal,
        lambda path: path,
        audit=AuditHub(),
        request_values=True,
        masker=journal.masker,
    )
    assert lane is not None
    lane.attach()
    try:
        service = SideEffectsService(SimpleNamespace(sensors=lane, journal=journal), journal.masker)
        if trigger == "clear":
            service.clear_recording()
        else:
            lane.request_started()
            lane.pause("files")
            lane.unpause("files")
            lane.request_ended("0" * 16)
        agent = service.agent_report(None, None)
        report = service.report()
    finally:
        lane.detach()
    assert _values(agent) == [False, 0, -1, -1, -1]
    assert agent["requestsNotSampled"] is None
    assert report["requestsNotSampled"] is None
    assert not any("Request-value matching:" in line for line in report["limitations"])
