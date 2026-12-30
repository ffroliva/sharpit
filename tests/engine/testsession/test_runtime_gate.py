"""The runtime gate's evaluator: a proven observation fails, and only complete evidence passes.

The reports are built by the functions that answer ``get_side_effects`` and ``get_runtime_insights``, so a key those
add is mutated here too.
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Iterator
from dataclasses import replace
from itertools import permutations
from typing import Any

import pytest

from _gate_reports import HTTP, SITE, request_values
from _gate_reports import row as _row
from _gate_reports import sinks as _sinks
from _gate_reports import view as _view
from sharpit.engine.collectors.sideeffects import agent_report, display
from sharpit.engine.sensors.gaps import REASONS
from sharpit.engine.sensors.sinks import checks, matcher
from sharpit.engine.testsession import runtime_gate as gate
from sharpit.engine.testsession.runtime_gate import SINK_KIND, Evidence, GateResult

PASSED = GateResult(SINK_KIND, "PASS")
ABSENT: Any = object()


def _judge(report: object, view: object = None) -> GateResult:
    """The result without its sentences, which have their own tests."""
    (result,) = gate.evaluate([SINK_KIND], report, _view() if view is None else view)
    return _bare(result)


def _bare(result: GateResult) -> GateResult:
    return replace(result, details=())


def _judge_evidence(evidence: Evidence) -> GateResult:
    return _bare(gate.judge([SINK_KIND], evidence)[0])


def _not_assessed(reason: str, kind: str = SINK_KIND) -> GateResult:
    return GateResult(kind, "NOT_ASSESSED", reason)


# --- BootUI's tests, but for the policy (its duplicate, empty and malformed kinds), which sharpit does not have yet


def test_an_observed_row_is_a_violation_with_its_affected_count() -> None:
    # ported: CiRuntimeGateTests.anObservedRowIsAViolationWithItsAffectedCount
    assert _judge(_sinks(_row(count=3))) == GateResult(SINK_KIND, "VIOLATION", "-", 3, (SITE,))


def test_an_evaluated_check_without_a_row_passes() -> None:
    # ported: CiRuntimeGateTests.anEvaluatedCheckWithoutARowPasses
    assert _judge(_sinks()) == PASSED


@pytest.mark.parametrize("kind", ["anonymous-success-on-restricted-route", "anonymous-data-reach"])
def test_a_check_that_did_not_run_is_not_assessed(kind: str) -> None:
    # ported: CiRuntimeGateTests.aCheckThatDidNotRunOrRanPartlyIsNotAssessed
    assert _bare(gate.evaluate([kind], _sinks(), _view())[0]) == _not_assessed("CHECK_NOT_RUN", kind)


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
    assert _judge(_sinks(), _view(0)) == _not_assessed("NO_REQUESTS")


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
    # differs from CiRuntimeGateTests.theSinkKindDoesNotNeedRuntimeInsights: row ci:runtime-gate-window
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
    values = request_values(values=6, checks=9, sqlChecks=9, requestsNotSampled=1)
    assert _judge(_sinks(**values)) == _not_assessed("PARTIAL_CAPTURE")


@pytest.mark.parametrize("left_out", [None, 1])
def test_the_number_the_sampling_left_out_blocks_by_itself_unless_it_is_zero(left_out: int | None) -> None:
    assert _judge(_sinks(requestsNotSampled=0)).status == "PASS"
    assert _judge(_sinks(requestsNotSampled=left_out)) == _not_assessed("PARTIAL_CAPTURE")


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


@pytest.mark.parametrize("reason", sorted(REASONS))
def test_every_reason_of_the_ledger_is_not_assessed_and_named(reason: str) -> None:
    (result,) = gate.evaluate([SINK_KIND], _sinks(gaps=(reason,)), _view())
    assert _bare(result) == _not_assessed("PARTIAL_CAPTURE")
    what, action = REASONS[reason]
    assert result.details[1:] == (f"{reason}: 1 {what}; {action}.",)


def test_a_reason_the_gate_does_not_know_blocks_and_is_not_repeated() -> None:
    (result,) = gate.evaluate([SINK_KIND], _sinks(gaps=("private reason",)), _view())
    assert _bare(result) == _not_assessed("PARTIAL_CAPTURE")
    assert [line.partition(":")[0] for line in result.details] == ["PARTIAL_CAPTURE", "unnamed"]
    assert "private" not in repr(result)


@pytest.mark.parametrize("change", [{"requestValueGaps": {}}, {"requestValueChecksSkipped": 0}])
def test_a_ledger_that_contradicts_the_skipped_checks_is_not_assessed(change: dict[str, Any]) -> None:
    assert _judge(_sinks(skipped=2, **change)) == _not_assessed("ERROR")


def test_rows_the_sensor_dropped_are_a_gap_although_the_ledger_is_silent() -> None:
    quiet = {"requestValueGaps": {}, "requestValueChecksSkipped": 0}
    assert _judge(_sinks(dropped=4, **quiet)) == _not_assessed("PARTIAL_CAPTURE")


def test_texts_compared_without_a_statement_among_them_prove_nothing() -> None:
    assert _judge(_sinks(checked=5, sql_checked=0)) == _not_assessed("NO_SINK_CHECKS")


@pytest.mark.parametrize("value", [None, "safe-method-dml", [1], [None], {}])
def test_evaluated_checks_that_are_no_list_of_names_are_unsupported(value: object) -> None:
    # as BootUI (CiRuntimeGate.java:347-349)
    assert _judge(_sinks(), _view(evaluatedChecks=value)) == _not_assessed("UNSUPPORTED")


def test_an_unknown_kind_is_not_assessed_beside_a_known_one() -> None:
    results = gate.evaluate([SINK_KIND, "repeated-selects"], _sinks(), _view())
    assert [_bare(result) for result in results] == [PASSED, _not_assessed("UNSUPPORTED", "repeated-selects")]


def test_the_sensors_that_must_record_are_these_three() -> None:
    assert set(gate.SENSORS) == {"security-sinks", "processes", "files"}


def test_the_row_kinds_are_those_the_sensors_write() -> None:
    written = {display.FILE_PATH if label == "file-path" else label for label in matcher._KIND_LABELS.values()}
    assert written == gate.SINK_ROW_KINDS


def test_the_check_kinds_are_those_the_sensors_write() -> None:
    assert checks.KINDS == gate.CHECK_ROW_KINDS


def test_a_result_repeats_no_text_of_the_reports() -> None:
    reports = (_sinks(_row()), _sinks(omitted=1), _sinks(_row("private kind")), _sinks(skipped=1), _sinks())
    results = [gate.evaluate([SINK_KIND], report, _view()) for report in reports]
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
    "rows": set(_row()) - {"sensor", "kind", "count"},
    "coverage": {"events", "byRequestId", "byExecutionId", "byTraceId", "unlinked"},
}
# Read for their type only: which checks of Runtime Insights ran says nothing of the sinks
EVALUATED = ("insights", "evaluatedChecks")
# An answer without the entry is a whole one
FEWER_IS_AS_GOOD = ((*EVALUATED, 0), ("insights", "coverage", 1))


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
    if value is ABSENT and path in FEWER_IS_AS_GOOD:
        return None
    if type(old) is type(value) and value != [None]:
        # a value too short to be held is a stated limit: any count of them is as good as another
        counted = type(old) is int and (old > 0 or path[-1] == "requestValuesTooShort")
        as_good = path[:2] == EVALUATED or (counted and 0 < value < 2**63)
        if old == value or as_good:
            return None
    if value is ABSENT:
        del holder[path[-1]]
    else:
        holder[path[-1]] = value
    return changed


def _unread(path: tuple[Any, ...], reports: dict[str, Any]) -> bool:
    name = ".".join(map(str, path))
    if name in UNREAD_TEXT or (len(path) >= 4 and path[3] in UNREAD_KEYS.get(path[1], ())):
        return True
    if path[1:] == ("coverage", 1, "source"):  # of a source but ``http`` only what it dropped is read
        return True
    if len(path) < 3 or path[1] != "sensors":
        return False
    sensor = reports["effects"]["sensors"][path[2]]["id"]
    # the sensors that hand no text to the matcher; what the two that do have lost is their own rows, not a check
    return sensor not in gate.SENSORS or (path[3:] == ("dropped",) and sensor != "security-sinks")


def _survivors() -> tuple[set[str], set[str], int]:
    """The read paths, then the unread ones, that still pass when broken; and how many mutants were judged."""
    reports = {"effects": _sinks(_row("weak digest", 9)), "insights": _view()}
    clean = gate.evaluate([SINK_KIND], *reports.values())
    read, unread, judged = set[str](), set[str](), 0
    for path in _paths(reports):
        if len(path) == 1:
            continue
        for value in REPLACEMENTS:
            if (broken := _broken(reports, path, value)) is None:
                continue
            judged += 1
            if gate.evaluate([SINK_KIND], *broken.values()) != clean:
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

IDLE = (_sinks(held=0, checked=0), _view(0))


def test_the_counters_of_two_applications_are_added_and_judged_once() -> None:
    merged = gate.merge([gate.read(*IDLE), gate.read(_sinks(), _view())])
    assert _judge_evidence(merged) == PASSED


def _counts(**changes: Any) -> dict[str, Any]:
    clean = {"requests": 1, "requestsWithValues": 1, "values": 1, "checks": 1, "sqlChecks": 1}
    return {**dict.fromkeys(gate.COUNTS, 0), **clean, **changes}


def test_every_counter_is_added() -> None:
    names = sorted(gate.COUNTS)
    one = Evidence(("a:b",), ("ERROR",), {name: at for at, name in enumerate(names)})
    two = Evidence(("a:c", "a:b"), ("UNAVAILABLE",), {name: at * 10 for at, name in enumerate(names)})
    total = {name: at * 11 for at, name in enumerate(names)}
    assert gate.merge([one, two]) == Evidence(("a:b", "a:c"), ("ERROR", "UNAVAILABLE"), total)


def test_which_call_sites_are_kept_does_not_depend_on_the_order_of_the_parts() -> None:
    parts = [Evidence(tuple(f"a:f{i}{j}" for j in range(4)), counts=_counts(affected=1)) for i in range(3)]
    kept = {gate.merge([gate.merge(order[:2]), order[2]]).call_sites for order in permutations(parts)}
    assert kept == {("a:f00", "a:f01", "a:f02", "a:f03", "a:f10")}


@pytest.mark.parametrize(
    ("report", "view", "reason"),
    [
        (_sinks(skipped=1), _view(), "PARTIAL_CAPTURE"),
        (_sinks(requestValueChecksSkipped=-1), _view(), "ERROR"),
        (_sinks(requestValueMatching=False), _view(), "REQUEST_VALUES_OFF"),
        (_sinks(off=("files",)), _view(), "SENSOR_NOT_RECORDING"),
        (_sinks(), _view(complete=False), "PARTIAL_CAPTURE"),
        ({"available": False}, _view(), "UNAVAILABLE"),
        (_sinks(gaps=("psycopg",)), _view(), "PARTIAL_CAPTURE"),
    ],
)
def test_one_application_that_cannot_be_assessed_blocks_the_others(report: Any, view: Any, reason: str) -> None:
    clean = gate.read(_sinks(skipped=0, held=9, checked=9), _view())
    merged = gate.merge([clean, gate.read(report, view), clean])
    assert _judge_evidence(merged) == _not_assessed(reason)


@pytest.mark.parametrize(
    "change",
    [
        {"counts": _counts(requests=True)}, {"counts": _counts(values=1.5)}, {"counts": _counts(checks="x")},
        {"counts": _counts(late=-1)}, {"counts": _counts(omitted=math.nan)}, {"counts": _counts(future=0)},
        {"counts": None}, {"counts": {}}, {"counts": []}, {"counts": {1: 1}},
        {"gaps": ("future gap",)}, {"gaps": None}, {"gaps": ["PARTIAL_CAPTURE"]}, {"gaps": ({},)},
        {"call_sites": ("select * from private",)}, {"call_sites": (1,)}, {"call_sites": None},
    ],
)  # fmt: skip
def test_evidence_that_is_not_sound_poisons_the_sum(change: dict[str, Any]) -> None:
    broken = Evidence(**{"counts": _counts(), **change})
    assert _judge_evidence(gate.merge([Evidence(counts=_counts()), broken])) == _not_assessed("ERROR")
    assert _judge_evidence(broken) == _not_assessed("ERROR")


@pytest.mark.parametrize("name", sorted(gate._MEASURES))
def test_evidence_without_one_of_its_counts_is_not_sound(name: str) -> None:
    counts = _counts()
    del counts[name]
    assert _judge_evidence(Evidence(counts=counts)) == _not_assessed("ERROR")


def test_one_violation_is_enough() -> None:
    merged = gate.merge(
        [gate.read(_sinks(), _view()), gate.read(_sinks(_row(count=2)), _view()), Evidence(gaps=("ERROR",))]
    )
    assert _judge_evidence(merged) == GateResult(SINK_KIND, "VIOLATION", "-", 2, (SITE,))


def test_no_evidence_at_all_is_not_assessed() -> None:
    assert _judge_evidence(gate.merge([])) == _not_assessed("ERROR")


def test_the_named_reason_does_not_depend_on_the_order_of_the_parts() -> None:
    parts = [Evidence(gaps=(reason,)) for reason in ("PARTIAL_CAPTURE", "UNAVAILABLE", "REQUEST_VALUES_OFF")]
    reasons = {_judge_evidence(gate.merge(order)).reason for order in permutations(parts)}
    assert reasons == {"UNAVAILABLE"}


# --- a violation is never lost, and nothing raises


@pytest.mark.parametrize(
    "change",
    [
        {"later": 1}, {"query": "other"}, {"available": False}, {"available": None}, {"sensors": None},
        {"matched": 10**30}, {"requestValueGaps": None}, {"requestValueGaps": {"private": -1}},
    ],
)  # fmt: skip
def test_a_violation_outlives_whatever_else_is_wrong_and_that_is_told(change: dict[str, Any]) -> None:
    (result,) = gate.evaluate([SINK_KIND], _sinks(_row(count=2), **change), None)
    assert _bare(result) == GateResult(SINK_KIND, "VIOLATION", "-", 2, (SITE,))
    assert [line for line in result.details if line.startswith("ERROR: ")]


@pytest.mark.parametrize("key", sorted(gate.SIDE_EFFECTS_KEYS - {"rows"}))
def test_a_violation_outlives_a_missing_key(key: str) -> None:
    report = _sinks(_row(count=2))
    del report[key]
    assert _judge(report).status == "VIOLATION"


def _deep() -> list[Any]:
    nested: list[Any] = []
    for _ in range(10_000):
        nested = [nested]
    return nested


def test_hostile_evidence_raises_nothing_and_does_not_pass() -> None:
    hostile: list[Any] = [10**5000, _deep(), [10**5000], [_deep()], {"a": _deep()}, "x" * 10**6, [None] * 10**5]
    effects, insights = _sinks(), _view()
    read = gate.SIDE_EFFECTS_KEYS - {"unavailableReason", "limitations"}  # the two are text for a reader
    reports = [({**effects, key: value}, insights) for key in read for value in hostile]
    reports += [(effects, {**insights, key: value}) for key in ("requests", "coverage") for value in hostile]
    reports += [(_sinks({**_row(), key: value}), insights) for key in ("sensor", "kind", "count") for value in hostile]
    assert {_judge(*pair).status for pair in reports} == {"NOT_ASSESSED"}
    ledgers = [{"private": value} for value in hostile] + [{"sqlite3": value} for value in hostile]
    assert {_judge({**effects, "requestValueGaps": ledger}).status for ledger in ledgers} == {"NOT_ASSESSED"}
    checks = [_judge(effects, {**insights, "evaluatedChecks": value}).status for value in hostile]
    assert checks == ["NOT_ASSESSED"] * len(hostile)


# --- the sentences


@pytest.mark.parametrize("reason", gate._REASONS)
def test_every_code_says_what_to_do_in_one_sentence(reason: str) -> None:
    sentence = gate._ACTIONS[reason]
    assert sentence.endswith(".")
    assert ". " not in sentence
    assert ": " in sentence


def test_all_that_is_wrong_is_told_the_first_code_first() -> None:
    report = _sinks(skipped=2, unconfirmed=1, gaps=("psycopg", "sqlite3"))
    (result,) = gate.evaluate([SINK_KIND], report, _view(complete=False))
    assert [line.partition(":")[0] for line in result.details] == [
        "PARTIAL_CAPTURE", "window", "pairsSkipped", "sqlite3", "psycopg",
    ]  # fmt: skip


def test_a_pass_says_what_was_compared_and_what_was_not() -> None:
    values = request_values(requests=2, values=6, checks=9, sqlChecks=4, valuesTooShort=2)
    (result,) = gate.evaluate([SINK_KIND], _sinks(**values), _view(requests=3))
    assert result.status == "PASS"
    assert result.details[0] == (
        "6 held values (4 to 256 characters) of 2 requests were compared with 9 texts of their own request, 4 of them"
        " SQL statements; none of the compared texts contained one as it was sent. 2 shorter values were not compared."
        f" Watched: {', '.join(gate.WATCHED)}. Calls that are not listed or were not made are not judged."
        " Limits: sharpit docs decision-runtime-gate."
    )


CLAIMS = re.compile(r"\b(?:un|in)?(?:safe|clean|secure)(?:ly|ty|r|st)?\b", re.IGNORECASE)


def test_no_word_of_the_output_judges_the_application() -> None:
    """A gate tells what was compared: nothing it prints says that a route or an application is safe, clean, secure."""
    counts = {**dict.fromkeys(gate.COUNTS, 1), "affected": 0}
    every_gap = Evidence(gaps=gate._REASONS, counts=counts)
    evidence = [every_gap, Evidence(counts=_counts()), Evidence(("a:b",), counts=_counts(affected=1))]
    results = [one for each in evidence for one in gate.judge([SINK_KIND, *gate.REFUSED_KINDS, "other"], each)]
    printed = [line for one in results for line in (one.kind, one.status, one.reason, *one.details)]
    assert {one.status for one in results} == {"PASS", "VIOLATION", "NOT_ASSESSED"}
    started = {line.partition(":")[0] for line in printed}
    assert {*gate._REASONS, *gate._LOST, *(f"Limit {limit.id}" for limit in gate.LIMITS)} - started == set()
    assert [line for line in printed if CLAIMS.search(line)] == []


def test_the_shorter_values_of_several_applications_are_added() -> None:
    parts = [gate.read(_sinks(**request_values(requests=1, values=1, checks=1, sqlChecks=1, **short)), _view())
             for short in ({"valuesTooShort": 2}, {"valuesTooShort": 3}, {})]  # fmt: skip
    (result,) = gate.judge([SINK_KIND], gate.merge(parts))
    assert result.status == "PASS"
    assert " 5 shorter values were not compared. " in result.details[0]


# --- a violation in evidence that is not sound


@pytest.mark.parametrize("given", ["a list as JSON gives it", "a site that is none"])
def test_the_violation_of_an_unsound_part_keeps_its_call_sites(given: str) -> None:
    sites: Any = [SITE] if given.startswith("a list") else (SITE, "select * from private")
    broken = Evidence(sites, counts=_counts(affected=2))
    (result,) = gate.judge([SINK_KIND], gate.merge([Evidence(counts=_counts()), broken]))
    assert _bare(result) == GateResult(SINK_KIND, "VIOLATION", "-", 2, (SITE,))
    assert result.details[1].startswith("ERROR: ")


@pytest.mark.parametrize("affected", [-1, 0, True, 1.0, "2", None])
def test_an_unsound_part_without_a_count_of_rows_proves_no_violation(affected: Any) -> None:
    broken = Evidence((SITE,), counts=_counts(affected=affected, checks=-1))
    assert _judge_evidence(gate.merge([Evidence(counts=_counts()), broken])) == _not_assessed("ERROR")
