"""The runtime gate's evaluator: a proven observation fails, and only complete evidence passes.

The reports are built by the functions that answer ``get_side_effects`` and ``get_runtime_insights``, so a key those
add is mutated here too.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Iterator
from itertools import permutations
from typing import Any

import pytest

from sharpit.engine.collectors.insights import agent_view
from sharpit.engine.collectors.sideeffects import agent_report, display
from sharpit.engine.sensors.floor import SIDE_EFFECT_SENSORS
from sharpit.engine.sensors.sinks import checks, matcher
from sharpit.engine.testsession import runtime_gate as gate
from sharpit.engine.testsession.runtime_gate import SINK_KIND, Evidence, GateResult

REFUSED = "anonymous-data-reach"
SITE = "app.repo:OwnerRepository.find"
_LINKED = {"byRequestId": 3, "byExecutionId": 0, "byTraceId": 0, "unlinked": 0}
HTTP = {"source": "http", "events": 3, **_LINKED, "dropped": 0}
SQL = {**HTTP, "source": "sql"}
SQL_CHECK = "safe-method-dml"  # the check of Runtime Insights that says whether SQL was recorded, wholly or in part
PASSED = GateResult(SINK_KIND, "PASS")
ABSENT: Any = object()


def _row(kind: str = "SQL text", count: Any = 1, site: str | None = SITE) -> dict[str, Any]:
    return {
        "scope": "route",
        "attribution": "GET /private-route",
        "sensor": "security-sinks",
        "kind": kind,
        "target": "private target",
        "callSite": site,
        "count": count,
        "completed": 0,
        "detail": "private detail",
    }


def _sinks(
    *rows: dict[str, Any],
    held: int = 6,
    checked: int = 1,
    skipped: int = 0,
    dropped: int = 0,
    unconfirmed: int = 0,
    omitted: int = 0,
    off: tuple[str, ...] = (),
    **changes: Any,
) -> dict[str, Any]:
    """The answer of ``get_side_effects`` for ``security-sinks``, of a complete session unless a parameter says so."""
    holder = {**dict.fromkeys(agent_report._SKIPPED, 0), "values": held, "checks": checked, "pairsSkipped": skipped}
    sensors = [
        {
            "id": name,
            "group": group,
            "label": label,
            "state": "disabled" if name in off else "recording",
            "reason": None,
            "rows": 0,
            "occurrences": 0,
            "dropped": dropped if name == "security-sinks" else 0,
            "hooks": [],
            "toggle": None,
        }
        for name, group, label in SIDE_EFFECT_SENSORS
    ]
    values = agent_report.request_values(holder, True, unconfirmed, (), False)
    matched = len(rows) + omitted
    report = agent_report.agent_dto(True, None, "security-sinks", sensors, rows, matched, ["private"], values)
    return {**report, **changes}


def _view(
    requests: int = 3, complete: Any = True, *, statements: int = 3, sql: str | None = None, **changes: Any
) -> dict[str, Any]:
    """The answer of ``get_runtime_insights``; ``sql`` is what it says of ``SQL_CHECK`` when that is not evaluated."""
    not_run = [f"{REFUSED}: NOT_APPLICABLE, sharpit observes no authorization decision"]
    window = agent_view._WindowCoverage(
        requests=requests,
        coverage=[dict(HTTP), {**SQL, "byRequestId": statements}] if requests else [],
        not_run=not_run if sql is None else [*not_run, f"{SQL_CHECK}: {sql}"],
        not_exercised=[],
        not_exercised_omitted=0,
        evaluated_checks=[SQL_CHECK] if sql is None else [],
        complete_window=complete,
        exercised_owner_counts={},
    )
    none = agent_view._ObservationSlice(observations=[], omitted=0, insufficient=0, partial=0)
    return {**agent_view._list(True, None, SINK_KIND, window, none, ["private"], []), **changes}


def _judge(report: object, view: object = None) -> GateResult:
    (result,) = gate.evaluate([SINK_KIND], report, _view() if view is None else view)
    return result


def _not_assessed(reason: str, kind: str = SINK_KIND) -> GateResult:
    return GateResult(kind, "NOT_ASSESSED", reason)


# --- the 20 tests of BootUI


def test_an_observed_row_is_a_violation_with_its_affected_count() -> None:
    # ported: CiRuntimeGateTests.anObservedRowIsAViolationWithItsAffectedCount
    assert _judge(_sinks(_row(count=3))) == GateResult(SINK_KIND, "VIOLATION", "-", 3, (SITE,))


def test_an_evaluated_check_without_a_row_passes() -> None:
    # ported: CiRuntimeGateTests.anEvaluatedCheckWithoutARowPasses
    assert _judge(_sinks()) == PASSED


@pytest.mark.parametrize("kind", ["anonymous-success-on-restricted-route", "anonymous-data-reach"])
def test_a_check_that_did_not_run_is_not_assessed(kind: str) -> None:
    # ported: CiRuntimeGateTests.aCheckThatDidNotRunOrRanPartlyIsNotAssessed
    assert gate.evaluate([kind], _sinks(), _view()) == (_not_assessed("CHECK_NOT_RUN", kind),)


@pytest.mark.parametrize("change", [{"skipped": 1}, {"unconfirmed": 1}, {"held": 0}, {"checked": 0}])
def test_incomplete_evidence_is_not_assessed(change: dict[str, int]) -> None:
    # ported: CiRuntimeGateTests.incompleteRowsAreNotAssessed
    assert _judge(_sinks(**change)).status == "NOT_ASSESSED"


def test_omitted_rows_cannot_pass() -> None:
    # ported: CiRuntimeGateTests.omittedRowsOrAPausedCaptureCannotPass
    assert _judge(_sinks(omitted=1)) == _not_assessed("OMITTED")


def test_a_paused_capture_cannot_pass() -> None:
    # ported: CiRuntimeGateTests.omittedRowsOrAPausedCaptureCannotPass
    assert _judge(_sinks(), _view(complete=False)) == _not_assessed("PARTIAL_CAPTURE")


@pytest.mark.parametrize("position", [0, 1])
def test_an_unavailable_report_is_not_assessed(position: int) -> None:
    # ported: CiRuntimeGateTests.anUnavailableJournalIsNotAssessed
    reports = [_sinks(), _view()]
    reports[position] = {"available": False, "unavailableReason": "private"}
    assert _judge(*reports) == _not_assessed("UNAVAILABLE")


def test_a_proven_observation_outranks_every_gap() -> None:
    # ported: CiRuntimeGateTests.aProvenObservationOutranksAGapInTheSameCheck
    report = _sinks(_row(count=2), dropped=4, skipped=3, unconfirmed=1, omitted=2, off=("files",))
    assert _judge(report, _view(complete=False)) == GateResult(SINK_KIND, "VIOLATION", "-", 2, (SITE,))


def test_a_window_without_a_request_is_not_assessed() -> None:
    # ported: CiRuntimeGateTests.cleanEvidenceMustPositivelyNameTheEvaluatedCheck
    assert _judge(_sinks(), _view(0, sql=SQL_IDLE)) == _not_assessed("NO_REQUESTS")


def test_a_window_that_does_not_say_whether_it_is_complete_is_not_assessed() -> None:
    # ported: CiRuntimeGateTests.lostOrMalformedEvidenceCannotBecomeACleanGate
    assert _judge(_sinks(), _view(complete=None)) == _not_assessed("UNSUPPORTED")


def test_a_source_that_dropped_events_is_not_assessed() -> None:
    # ported: CiRuntimeGateTests.lostOrMalformedEvidenceCannotBecomeACleanGate
    assert _judge(_sinks(), _view(coverage=[{**HTTP, "dropped": 1}])) == _not_assessed("PARTIAL_CAPTURE")


@pytest.mark.parametrize("change", [{"omitted": 0.5}, {"rows": [None]}, {"query": "other"}])
def test_malformed_evidence_is_not_assessed(change: dict[str, Any]) -> None:
    # ported: CiRuntimeGateTests.lostOrMalformedEvidenceCannotBecomeACleanGate
    assert _judge(_sinks(**change)) == _not_assessed("ERROR")


def test_lost_evidence_is_no_clean_start() -> None:
    # ported: CiRuntimeGateTests.lostOrMalformedEvidenceCannotBecomeACleanGate
    assert gate.start(_sinks(held=0, checked=0), _view(0, complete=False)) == "PARTIAL_CAPTURE"


def test_holding_values_without_checking_a_sink_is_not_coverage() -> None:
    # ported: CiRuntimeGateTests.holdingValuesWithoutCheckingASinkIsNotCoverage
    assert _judge(_sinks(checked=0)) == _not_assessed("NO_SINK_CHECKS")


@pytest.mark.parametrize("change", [{}, {"checked": 0}, {"held": 0}])
def test_a_window_that_starts_after_eligible_traffic_is_no_clean_start(change: dict[str, int]) -> None:
    # ported: CiRuntimeGateTests.theEvidenceWindowMustStartBeforeAnyEligibleTraffic
    assert gate.start(_sinks(**change), _view()) == "PREEXISTING_EVIDENCE"


def test_a_row_from_before_the_window_is_no_clean_start() -> None:
    # ported: CiRuntimeGateTests.theEvidenceWindowMustStartBeforeAnyEligibleTraffic
    assert gate.start(_sinks(_row(), dropped=1), _view()) == "PREEXISTING_EVIDENCE"


def test_an_empty_window_is_a_clean_start() -> None:
    # ported: CiRuntimeGateTests.theEvidenceWindowMustStartBeforeAnyEligibleTraffic
    assert gate.start(*IDLE) is None


@pytest.mark.parametrize("change", [{"omitted": 1}, {"unconfirmed": 1}])
def test_an_omitted_or_unconfirmed_match_is_no_clean_start(change: dict[str, int]) -> None:
    # ported: CiRuntimeGateTests.anOmittedBaselineCannotMasqueradeAsAnEmptyWindow
    assert gate.start(_sinks(held=0, checked=0, **change), _view(0)) == "PREEXISTING_EVIDENCE"


def test_rows_of_a_security_check_are_no_request_input() -> None:
    # ported: CiRuntimeGateTests.rowsOfAnotherKindAreIgnored
    assert _judge(_sinks(*(_row(kind, 9) for kind in sorted(checks.KINDS)))) == PASSED


@pytest.mark.parametrize("report", [{"available": True}, {}, None, [], "report", {"available": 1}])
def test_a_malformed_report_is_rejected(report: object) -> None:
    # ported: CiRuntimeGateTests.aMalformedReportIsRejected
    assert _judge(report) == _not_assessed("ERROR")


def test_the_kind_that_can_be_gated_has_no_problem() -> None:
    # ported: CiRuntimeGateTests.policyNamesOnlyGateableKindsAndRequiresInsights
    assert gate.kind_problem(SINK_KIND) is None


def test_a_kind_that_cannot_be_gated_is_refused_by_name() -> None:
    # ported: CiRuntimeGateTests.policyNamesOnlyGateableKindsAndRequiresInsights
    assert gate.kind_problem("repeated-selects") == (
        "cannot gate on repeated-selects; supported kinds: request-input-in-sink"
    )


@pytest.mark.parametrize("kind", ["anonymous-success-on-restricted-route", "anonymous-data-reach"])
def test_a_kind_sharpit_cannot_observe_is_refused_with_the_reason(kind: str) -> None:
    assert gate.kind_problem(kind) == (
        f"cannot gate on {kind}: sharpit observes no authorization decision, so it cannot tell whether an anonymous "
        "request was let through; supported kinds: request-input-in-sink"
    )


@pytest.mark.parametrize("kind", ["SQL text", "command", "file path", "outbound URL", "expression", "template"])
def test_a_confirmed_row_of_every_sink_kind_is_a_violation_and_check_rows_are_not(kind: str) -> None:
    # ported: CiRuntimeGateTests.aConfirmedSinkRowAcrossAllSevenSinkKindsIsAViolationAndJdkCheckRowsAreNot
    result = _judge(_sinks(_row(kind, 3), _row("weak digest", 9, "app:other")))
    assert result == GateResult(SINK_KIND, "VIOLATION", "-", 3, (SITE,))


@pytest.mark.parametrize("kind", ["future sink kind", "JNDI lookup", None, ["SQL text"]])
def test_an_unknown_row_kind_is_not_assessed(kind: Any) -> None:
    # ported: CiRuntimeGateTests.aConfirmedSinkRowAcrossAllSevenSinkKindsIsAViolationAndJdkCheckRowsAreNot
    assert _judge(_sinks(_row(kind))) == _not_assessed("UNSUPPORTED")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"requestValueMatching": False}, "REQUEST_VALUES_OFF"),
        ({"requestValueMatching": None}, "UNSUPPORTED"),
        ({"off": ("security-sinks",)}, "SENSOR_NOT_RECORDING"),
        ({"dropped": 4}, "PARTIAL_CAPTURE"),
        ({"unconfirmed": 1}, "UNCONFIRMED"),
        ({"omitted": 2}, "OMITTED"),
    ],
)
def test_matching_that_is_off_unknown_paused_lossy_or_pending_cannot_pass(change: dict[str, Any], reason: str) -> None:
    # ported: CiRuntimeGateTests.sinkMatchingThatIsOffUnknownPausedLossyOrPendingCannotPass
    assert _judge(_sinks(**change)) == _not_assessed(reason)


def test_the_sink_kind_needs_the_window_of_runtime_insights() -> None:
    # ported: CiRuntimeGateTests.theSinkKindDoesNotNeedRuntimeInsights
    assert _judge(_sinks(), {}) == _not_assessed("ERROR")


def test_a_violation_keeps_up_to_five_distinct_well_formed_call_sites() -> None:
    # ported: CiRuntimeGateTests.aSinkViolationKeepsUpToFiveDistinctWellFormedCallSites
    sites = ["select * from private where x = 1", None, "app:f\n", "app:find0", *(f"app:find{i}" for i in range(6))]
    result = _judge(_sinks(*(_row(site=site) for site in sites)))
    assert result.call_sites == ("app:find0", "app:find1", "app:find2", "app:find3", "app:find4")


@pytest.mark.parametrize("site", ["__main__:read_path", "my-app.main:make.<locals>.<lambda>", "?:run", "größe:lädt"])
def test_a_call_site_as_sharpit_writes_it_is_kept(site: str) -> None:
    assert _judge(_sinks(_row(site=site))).call_sites == (site,)


@pytest.mark.parametrize(
    ("change", "reason"), [({"held": 0, "checked": 0}, "NO_REQUEST_VALUES"), ({"skipped": 2}, "PARTIAL_CAPTURE")]
)
def test_matching_that_held_no_value_or_skipped_checks_cannot_pass(change: dict[str, int], reason: str) -> None:
    # ported: CiRuntimeGateTests.sinkMatchingThatCheckedNoRequestOrSkippedChecksCannotPass
    assert _judge(_sinks(**change)) == _not_assessed(reason)


def test_a_row_is_a_violation_although_checks_were_skipped() -> None:
    # ported: CiRuntimeGateTests.sinkMatchingThatCheckedNoRequestOrSkippedChecksCannotPass
    assert _judge(_sinks(_row(), held=0, skipped=2)).status == "VIOLATION"


# --- what sharpit asks beyond BootUI


@pytest.mark.parametrize("sensor", ["processes", "files"])
def test_a_sensor_that_hands_over_commands_or_file_paths_must_record(sensor: str) -> None:
    assert _judge(_sinks(off=(sensor,))) == _not_assessed("SENSOR_NOT_RECORDING")


def test_a_request_that_was_not_sampled_is_not_assessed() -> None:
    holder = {**dict.fromkeys(agent_report._SKIPPED, 0), "values": 6, "checks": 9, "requestsNotSampled": 1}
    values = agent_report.request_values(holder, True, 0, (), False)
    assert _judge(_sinks(**values)) == _not_assessed("PARTIAL_CAPTURE")


def test_a_counter_that_is_not_known_is_not_assessed() -> None:
    unknown = {**agent_report.REQUEST_VALUES_UNKNOWN, "requestValueMatching": True}
    assert _judge(_sinks(**unknown)) == _not_assessed("ERROR")


@pytest.mark.parametrize("position", [0, 1])
def test_a_report_with_an_unknown_key_is_not_assessed(position: int) -> None:
    reports = [_sinks(), _view()]
    reports[position]["schemaVersion"] = 2
    assert _judge(*reports) == _not_assessed("UNSUPPORTED")


def test_a_violation_is_kept_beside_a_row_that_cannot_be_read() -> None:
    report = _sinks(_row(count=2), _row("future sink kind"), _row(count=-1))
    assert _judge(report) == GateResult(SINK_KIND, "VIOLATION", "-", 2, (SITE,))


def test_a_row_of_another_sensor_contradicts_the_query() -> None:
    assert _judge(_sinks({**_row("weak digest"), "sensor": "files"})) == _not_assessed("ERROR")


def test_a_sensor_listed_twice_is_not_assessed() -> None:
    report = _sinks()
    report["sensors"].insert(0, {**report["sensors"][-1], "state": "disabled"})
    assert _judge(report) == _not_assessed("SENSOR_NOT_RECORDING")


SQL_OFF = "UNAVAILABLE, SQL capture is disabled (SHARPIT_SQL_TRACE_ENABLED=false), so no statement is recorded."
SQL_IDLE = "INSUFFICIENT, No eligible work was recorded for this check."


@pytest.mark.parametrize(
    ("sql", "statements"),
    [
        (SQL_OFF, 0),
        ("EVALUATED, partly: SQL capture is suspended for sqlite3 (its hook is detached)", 3),
        ("INSUFFICIENT, 3 statements were not read", 3),
        ("NOT_APPLICABLE", 0),
        (SQL_IDLE, 0),
        (None, 0),
    ],
)
def test_sql_that_was_not_wholly_recorded_in_a_request_is_not_assessed(sql: str | None, statements: int) -> None:
    assert _judge(_sinks(), _view(sql=sql, statements=statements)) == _not_assessed("SQL_NOT_RECORDED")


def test_one_of_the_two_sql_checks_is_enough() -> None:
    # plain sqlite3 has no transaction source, so repeated-selects is judged in part only
    assert _judge(_sinks(), _view(evaluatedChecks=["repeated-selects"])) == PASSED


def test_a_view_that_does_not_name_a_sql_check_is_not_assessed() -> None:
    assert _judge(_sinks(), _view(evaluatedChecks=["exception-hotspots"])) == _not_assessed("SQL_NOT_RECORDED")


def test_an_unknown_kind_is_not_assessed_beside_a_known_one() -> None:
    assert gate.evaluate([SINK_KIND, "repeated-selects"], _sinks(), _view()) == (
        PASSED,
        _not_assessed("UNSUPPORTED", "repeated-selects"),
    )


def test_the_sensors_that_must_record_are_these_three() -> None:
    assert set(gate.SENSORS) == {"security-sinks", "processes", "files"}


def test_the_row_kinds_are_those_the_sensors_write() -> None:
    written = {display.FILE_PATH if label == "file-path" else label for label in matcher._KIND_LABELS.values()}
    assert written == gate.SINK_ROW_KINDS


def test_the_check_kinds_are_those_the_sensors_write() -> None:
    assert checks.KINDS == gate.CHECK_ROW_KINDS


def test_a_result_repeats_no_text_of_the_reports() -> None:
    results = (_judge(_sinks(_row())), _judge(_sinks(omitted=1)), _judge(_sinks(_row("private kind"))))
    assert "private" not in repr(results)


# --- every key, broken in every way

REPLACEMENTS: tuple[Any, ...] = (
    ABSENT, None, "x", "true", -1, 0, 0.0, 1.0, math.nan, math.inf, 10**30, 1, 7, True, False, [], [None], {},
)  # fmt: skip
# Read by nobody: text for a reader, or a fact of another sensor or check. A new key fails the test until it is read.
UNREAD_TEXT = {
    "effects.unavailableReason", "effects.limitations", "effects.limitations.0",
    "insights.unavailableReason", "insights.query", "insights.checksNotRun", "insights.checksNotRun.0",
    "insights.observations", "insights.omitted", "insights.notExercised", "insights.notExercisedOmitted",
    "insights.limitations", "insights.limitations.0", "insights.next", "insights.insufficient", "insights.partial",
    "insights.exercisedOwnerCounts",
}  # fmt: skip
UNREAD_KEYS = {
    "sensors": {"group", "label", "reason", "rows", "occurrences", "hooks", "toggle"},
    "rows": {"scope", "attribution", "target", "callSite", "completed", "detail"},
    "coverage": {"events", "byRequestId", "byExecutionId", "byTraceId", "unlinked"},
}


def _paths(node: Any, prefix: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    for key, child in items:
        yield (*prefix, key)
        yield from _paths(child, (*prefix, key))


def _broken(reports: dict[str, Any], path: tuple[Any, ...], value: Any) -> dict[str, Any] | None:
    """``reports`` with one value replaced; None when that is no change, or a different count that is as good."""
    changed = copy.deepcopy(reports)
    holder = changed
    for key in path[:-1]:
        holder = holder[key]
    old = holder[path[-1]]
    if type(old) is type(value) and (old == value or (type(old) is int and old > 0 and 0 < value < 2**63)):
        return None
    if value is ABSENT:
        del holder[path[-1]]
    else:
        holder[path[-1]] = value
    return changed


def _unread(path: tuple[Any, ...], reports: dict[str, Any]) -> bool:
    name = ".".join(map(str, path))
    if path[1:] == ("coverage", 1, "byRequestId"):  # the statements of requests
        return False
    if name in UNREAD_TEXT or (len(path) == 4 and path[3] in UNREAD_KEYS.get(path[1], ())):
        return True
    if len(path) < 3 or path[1] != "sensors":
        return False
    sensor = reports["effects"]["sensors"][path[2]]["id"]
    # the sensors that hand no text to the matcher; what the two that do have lost is their own rows, not a check
    return sensor not in gate.SENSORS or (path[3:] == ("dropped",) and sensor != "security-sinks")


def _survivors() -> tuple[set[str], set[str], int]:
    """The read paths, then the unread ones, that still pass when broken; and how many mutants were judged."""
    reports = {"effects": _sinks(_row("weak digest", 9)), "insights": _view()}
    read, unread, judged = set[str](), set[str](), 0
    for path in _paths(reports):
        if len(path) == 1:
            continue
        for value in REPLACEMENTS:
            if (broken := _broken(reports, path, value)) is None:
                continue
            judged += 1
            if _judge(broken["effects"], broken["insights"]) != _judge(reports["effects"], reports["insights"]):
                continue
            (unread if _unread(path, reports) else read).add(".".join(map(str, path)))
    return read, unread, judged


def test_no_broken_value_of_a_key_that_is_read_passes() -> None:
    read, unread, judged = _survivors()
    assert read == set()
    assert unread  # a mutant that changes nothing is seen, so the empty set above is a finding
    assert judged > 1000


def test_a_whole_report_that_is_no_report_does_not_pass() -> None:
    passed = [
        (value, position)
        for value in (*REPLACEMENTS[1:], _view(), _sinks())
        for position in (0, 1)
        if (pair := [_sinks(), _view()])[position] != value
        and gate.evaluate([SINK_KIND], *(value if i == position else pair[i] for i in (0, 1)))[0].status == "PASS"
    ]
    assert passed == []


# --- several applications or processes: added first, judged once

IDLE = (_sinks(held=0, checked=0), _view(0, sql=SQL_IDLE, statements=0))


def test_the_counters_of_two_applications_are_added_and_judged_once() -> None:
    merged = gate.merge([gate.read(*IDLE), gate.read(_sinks(), _view())])
    assert gate.judge([SINK_KIND], merged) == (PASSED,)


def test_every_counter_is_added() -> None:
    one = Evidence(1, ("a:b",), ("ERROR",), 2, 3, 4, 5, 6, 7, 8)
    two = Evidence(10, ("a:c", "a:b"), ("ERROR", "UNAVAILABLE"), 20, 30, 40, 50, 60, 70, 80)
    assert gate.merge([one, two]) == Evidence(11, ("a:b", "a:c"), ("ERROR", "UNAVAILABLE"), 22, 33, 44, 55, 66, 77, 88)


def test_merged_call_sites_stay_at_five() -> None:
    parts = [Evidence(1, tuple(f"a:f{i}{j}" for j in range(4))) for i in range(2)]
    assert len(gate.merge(parts).call_sites) == 5


@pytest.mark.parametrize(
    ("report", "view", "reason"),
    [
        (_sinks(skipped=1), _view(), "PARTIAL_CAPTURE"),
        (_sinks(requestValueChecksSkipped=-1), _view(), "ERROR"),
        (_sinks(requestValueMatching=False), _view(), "REQUEST_VALUES_OFF"),
        (_sinks(off=("files",)), _view(), "SENSOR_NOT_RECORDING"),
        (_sinks(), _view(complete=False), "PARTIAL_CAPTURE"),
        ({"available": False}, _view(), "UNAVAILABLE"),
        (_sinks(), _view(sql=SQL_OFF, statements=0), "SQL_NOT_RECORDED"),
    ],
)
def test_one_application_that_cannot_be_assessed_blocks_the_others(report: Any, view: Any, reason: str) -> None:
    clean = gate.read(_sinks(skipped=0, held=9, checked=9), _view())
    merged = gate.merge([clean, gate.read(report, view), clean])
    assert gate.judge([SINK_KIND], merged) == (_not_assessed(reason),)


def test_a_process_whose_requests_ran_no_statement_does_not_block_the_others() -> None:
    merged = gate.merge([gate.read(_sinks(), _view(statements=0)), gate.read(_sinks(), _view())])
    assert gate.judge([SINK_KIND], merged) == (PASSED,)


GOOD = {"requests": 1, "values": 1, "checks": 1, "statements": 1}


@pytest.mark.parametrize(
    "change",
    [
        {"requests": True}, {"values": 1.5}, {"checks": "x"}, {"statements": None}, {"left_out": -1},
        {"unconfirmed": -1}, {"omitted": math.nan}, {"affected": -1}, {"gaps": ("future gap",)}, {"gaps": None},
        {"gaps": ["PARTIAL_CAPTURE"]},
        {"call_sites": ("select * from private",)}, {"call_sites": (1,)}, {"call_sites": None},
    ],
)  # fmt: skip
def test_evidence_that_is_not_sound_poisons_the_sum(change: dict[str, Any]) -> None:
    parts = [Evidence(**{**GOOD, **change}), Evidence(**GOOD, left_out=0, unconfirmed=1), Evidence(omitted=1)]
    assert gate.judge([SINK_KIND], gate.merge(parts)) == (_not_assessed("ERROR"),)


def test_evidence_that_is_not_sound_is_not_judged() -> None:
    assert gate.judge([SINK_KIND], Evidence(**{**GOOD, "values": 1.5})) == (_not_assessed("ERROR"),)


def test_one_violation_is_enough() -> None:
    merged = gate.merge(
        [gate.read(_sinks(), _view()), gate.read(_sinks(_row(count=2)), _view()), Evidence(gaps=("ERROR",))]
    )
    assert gate.judge([SINK_KIND], merged) == (GateResult(SINK_KIND, "VIOLATION", "-", 2, (SITE,)),)


def test_no_evidence_at_all_is_not_assessed() -> None:
    assert gate.judge([SINK_KIND], gate.merge([])) == (_not_assessed("NO_REQUESTS"),)


def test_the_named_reason_does_not_depend_on_the_order_of_the_parts() -> None:
    parts = [Evidence(gaps=(reason,)) for reason in ("PARTIAL_CAPTURE", "UNAVAILABLE", "REQUEST_VALUES_OFF")]
    reasons = {gate.judge([SINK_KIND], gate.merge(order))[0].reason for order in permutations(parts)}
    assert reasons == {"UNAVAILABLE"}
