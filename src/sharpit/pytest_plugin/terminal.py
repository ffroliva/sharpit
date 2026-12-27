"""Terminal summary rendering for pytest sessions."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from sharpit.engine.advisors.registry import ADVISORS
from sharpit.engine.testsession.facts import SessionFacts, mask_node_id
from sharpit.engine.testsession.gates import ADVISOR as TEST_RUNTIME_GATES
from sharpit.engine.testsession.gates import GATE_IDS, SWALLOWED, TEST_DOUBLE_NOTE
from sharpit.engine.testsession.outcome import deciding, unchecked_advisors, unchecked_gates
from sharpit.engine.testsession.report import TEST_RUNTIME, finding_fails
from sharpit.pytest_plugin.apps import AUTODETECT, DETECTED_BY, skip_reason
from sharpit.pytest_plugin.swallowed import SOURCE as SWALLOWED_SOURCE


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: Any) -> None:
    from sharpit import pytest_plugin

    plugin = cast(Any, pytest_plugin)
    del exitstatus
    data = getattr(config, "_sharpit_report", None)
    if data is None:
        return
    state = plugin._state(config)
    if state is None:
        return
    try:
        terminalreporter.write_sep("=", f"sharpit: {data['status']}")
        if (notice := app_notice(getattr(state, "autodetected", None), state.options.require_app, data)) is not None:
            terminalreporter.write_line(notice)
        _write_summary(terminalreporter, config, state, plugin, data)
    except Exception as exc:  # noqa: BLE001
        plugin._refresh_report_after_hook_failure(state, config, plugin._record_hook_failure(state.sink, exc))


def _write_summary(terminalreporter: Any, config: Any, state: Any, plugin: Any, data: dict[str, Any]) -> None:
    terminalreporter.write_line(f"status: {data['status']}")
    terminalreporter.write_line(f"tests with findings: {sum(1 for test in data['tests'] if test['findings'])}")
    parts = state.parts if plugin._xdist_controller(config, state) else [state.sink.facts]
    fail_on = data["gates"]["failOnSeverity"]
    failing = [f for f in data["findings"] if finding_fails(f, fail_on)]
    would_fail = (
        _would_fail(data, fail_on, [test for part in parts for test in part.tests])
        if state.options.report_only
        else None
    )
    notes = [f for f in data["findings"] if f["advisor"] != TEST_RUNTIME and not finding_fails(f, fail_on)]
    shown = data["findings"] if state.options.verbose else failing
    counts = plugin.Counter(finding["ruleId"] for finding in shown)  # facade seam: monkeypatchable
    terminalreporter.write_line("gate counts:")
    for rule, count in sorted(counts.items()):
        terminalreporter.write_line(f"  {rule}: {count}")
    terminalreporter.write_line("worst tests:")
    worst = sorted(
        (test for test in data["tests"] if test["findings"]),
        key=lambda test: (-len(test["findings"]), test["nodeId"]),
    )[:5]
    for test in worst:
        terminalreporter.write_line(
            f"  {mask_node_id(test['nodeId'], state.sink.masker)}: {len(test['findings'])} finding(s)"
        )
    if not worst:
        terminalreporter.write_line("  (none)")
    swallowed_to_show = (
        data["findings"]
        if state.options.verbose
        else [
            f for f in data["findings"] if finding_fails(f, fail_on) or (f["ruleId"] == SWALLOWED and f.get("reason"))
        ]
    )
    _write_swallowed(terminalreporter, swallowed_to_show)
    path = config.option.sharpit_report or config.getini("sharpit_report")
    terminalreporter.write_line(f"report: {path}")
    if notes and not state.options.verbose:
        terminalreporter.write_line(f"sharpit: {len(notes)} advisor notes in {path}")
    for warning in data["warnings"]:
        terminalreporter.write_line(f"warning: {warning}")
    if would_fail is not None:
        terminalreporter.write_line(f"sharpit report-only: {would_fail} tests would fail, status {data['status']}")
    capture_note = _swallowed_capture_note(parts, len(state.missing_workers))
    _write_coverage(terminalreporter, data, capture_note=capture_note)


def _write_swallowed(terminalreporter: Any, findings: list[dict[str, Any]]) -> None:
    """List swallowed-exception clauses with their distinct test counts; test-double notes appear when applicable."""
    clauses: dict[str, dict[str, bool]] = {}  # location -> test node id -> whether a test double raised it there
    reasons: dict[str, dict[str, str]] = {}
    for finding in findings:
        if finding["ruleId"] != SWALLOWED:
            continue
        doubles = clauses.setdefault(finding["target"], {})
        node = finding["testNodeId"]
        # a test counts once per clause; one real raise among its attempts clears the note
        doubles[node] = doubles.get(node, True) and TEST_DOUBLE_NOTE in finding["message"]
        if finding.get("reason"):
            reasons.setdefault(finding["target"], {})[node] = finding["reason"]
    if not clauses:
        return
    tests = {node for doubles in clauses.values() for node in doubles}
    terminalreporter.write_line(f"swallowed exceptions: {_count(len(clauses), 'clause')}, {_count(len(tests), 'test')}")
    ordered = sorted(clauses.items(), key=lambda item: (-len(item[1]), *_location_key(item[0])))
    for location, doubles in ordered[:5]:
        raised = sum(doubles.values())
        note = _double_note(raised, len(doubles))
        clause_reasons = sorted(set(reasons.get(location, {}).values()))
        reason_note = f", reason: {'; '.join(clause_reasons)}" if clause_reasons else ""
        terminalreporter.write_line(f"  {location}: {_count(len(doubles), 'test')}{note}{reason_note}")


def _double_note(raised: int, total: int) -> str:
    if raised == total:
        return f", {TEST_DOUBLE_NOTE}"
    return f", {raised} raised by a test double" if raised else ""


def _location_key(location: str) -> tuple[str, tuple[int, int | str]]:
    path, separator, line = location.rpartition(":")
    return path, (0, int(line)) if separator and line.isdecimal() else (1, location)


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _swallowed_capture_note(parts: list[SessionFacts], missing_workers: int) -> str:
    unavailable = [
        source
        for part in parts
        for source in part.sources
        if source["name"] == SWALLOWED_SOURCE and source["attached"] is False
    ]
    if not unavailable:
        return ""
    reasons = ", ".join(sorted({source["reason"] or "capture unavailable" for source in unavailable}))
    return f". {SWALLOWED} not attached on {len(unavailable)} of {len(parts) + missing_workers} processes: {reasons}"


def _write_coverage(
    terminalreporter: Any, data: dict[str, Any], *, gate_ids: Sequence[str] | None = None, capture_note: str = ""
) -> None:
    # advisors disabled leave no assessed app in the report, so the report alone decides
    not_ran_gates = unchecked_gates(data) if gate_ids is None else [g for g in GATE_IDS if g not in gate_ids]
    active_gates = [g for g in GATE_IDS if g not in not_ran_gates] if gate_ids is None else list(gate_ids)
    try:
        not_ran = unchecked_advisors(data)
        ran = sorted(spec.id for spec in ADVISORS if spec.id not in {*not_ran, TEST_RUNTIME_GATES})
        checked = [f"{TEST_RUNTIME_GATES} gates ({', '.join(active_gates)})"]
        checked.extend(f"{_advisor_name(advisor)} advisor" for advisor in ran)
        unchecked = [_advisor_name(advisor) for advisor in not_ran]
        terminalreporter.write_line(f"sharpit checked: {', '.join(checked)}{capture_note}")
    except Exception:  # noqa: BLE001
        terminalreporter.write_line("sharpit could not list what it checked")
        unchecked = [_advisor_name(spec.id) for spec in ADVISORS if spec.id != TEST_RUNTIME_GATES]
    did_not = [", ".join(unchecked)] if unchecked else []
    did_not.extend(not_ran_gates)
    did_not.extend(
        (
            "routes and SQL your tests did not exercise",
            "security testing (sharpit does no attack or penetration testing)",
        )
    )
    terminalreporter.write_line(f"sharpit did not check: {'; '.join(did_not)}")


def _advisor_name(advisor: str) -> str:
    return "REST API" if advisor == "rest-api" else advisor


def _would_fail(data: dict[str, Any], fail_on: str, tests: Sequence[Any] = ()) -> int:
    findings = {finding["fingerprint"]: finding for finding in data["findings"]}
    if tests:
        return sum(
            any(
                finding_fails(findings[finding["fingerprint"]], fail_on)
                for finding in test.findings
                if finding["fingerprint"] in findings
            )
            for test in deciding(tests)
        )
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for test in data["tests"]:
        key = (test["nodeId"], test["worker"])
        if key not in latest or test["attempt"] >= latest[key]["attempt"]:
            latest[key] = test
    return sum(
        any(
            finding_fails(findings[fingerprint], fail_on) for fingerprint in test["findings"] if fingerprint in findings
        )
        for test in latest.values()
    )


def app_notice(names: list[str] | None, require_app: bool, data: dict[str, Any]) -> str | None:
    """The autodetect line; None when autodetect did not decide (explicit app, installed app, advisors off)."""
    if names is None or (not names and require_app):
        return None
    if len(names) != 1:
        return f"sharpit: {skip_reason(names)}"
    apps: list[dict[str, Any]] = [app for a in data["advisors"] if a["advisor"] == "rest-api" for app in a["apps"]]
    if any(app["evidence"].get(AUTODETECT) is True for app in apps):
        return f"sharpit: {skip_reason((), bare=names[0])}"
    workers = {w for app in apps for w in app["evidence"].get(DETECTED_BY) or ()}
    plural = "" if len(workers) == 1 else "s"
    seen = f" on {len(workers)} xdist worker{plural}" if workers else ""
    return (
        f"sharpit: using app {names[0]}, detected from the modules the tests imported{seen}"
        " (pass --sharpit-app to choose)"
    )
