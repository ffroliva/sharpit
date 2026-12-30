"""Terminal summary rendering for pytest sessions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

from sharpit.engine.advisors.registry import ADVISORS
from sharpit.engine.masking import more
from sharpit.engine.testsession.baseline import owners_of
from sharpit.engine.testsession.facts import SessionFacts, TestFacts
from sharpit.engine.testsession.gates import ADVISOR as TEST_RUNTIME_GATES
from sharpit.engine.testsession.gates import GATE_IDS, SECRET_OUTPUT, SWALLOWED, TEST_DOUBLE_NOTE
from sharpit.engine.testsession.outcome import deciding, unchecked_advisors
from sharpit.engine.testsession.report import TEST_RUNTIME, finding_fails
from sharpit.engine.testsession.sink import report_masker
from sharpit.pytest_plugin.apps import AUTODETECT, DETECTED_BY, skip_reason
from sharpit.pytest_plugin.secret_output import shown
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
    terminalreporter = _Shown(terminalreporter, state)
    try:
        terminalreporter.write_sep("=", f"sharpit: {data['status']}")
        if (notice := app_notice(getattr(state, "autodetected", None), state.options.require_app, data)) is not None:
            terminalreporter.write_line(notice)
        _write_summary(terminalreporter, config, state, plugin, data)
    except Exception as exc:  # noqa: BLE001
        plugin._refresh_report_after_hook_failure(state, config, plugin._record_hook_failure(state.sink, exc))


class _Shown:
    """The terminal reporter; every line of the summary goes through the boundary here."""

    def __init__(self, reporter: Any, state: Any) -> None:
        self._reporter, self._state = reporter, state

    def write_line(self, line: str) -> None:
        self._reporter.write_line(more(shown(self._state, line)))

    def write_sep(self, sep: str, title: str) -> None:
        self._reporter.write_sep(sep, more(shown(self._state, title)))


def _write_summary(terminalreporter: Any, config: Any, state: Any, plugin: Any, data: dict[str, Any]) -> None:
    terminalreporter.write_line(f"status: {data['status']}")
    terminalreporter.write_line(f"tests with findings: {sum(1 for test in data['tests'] if test['findings'])}")
    fail_on = data["gates"]["failOnSeverity"]
    failing = [f for f in data["findings"] if finding_fails(f, fail_on)]
    parts = state.parts if plugin._xdist_controller(config, state) else [state.sink.facts]
    tests = [test for part in parts for test in part.tests]
    would_fail = _would_fail(data, fail_on, tests) if state.options.report_only else None
    notes = [f for f in data["findings"] if f["advisor"] != TEST_RUNTIME and not finding_fails(f, fail_on)]
    listed = data["findings"] if state.options.verbose else failing
    counts = plugin.Counter(finding["ruleId"] for finding in listed)  # facade seam: monkeypatchable
    terminalreporter.write_line("gate counts:")
    for rule, count in sorted(counts.items()):
        terminalreporter.write_line(f"  {rule}: {count}")
    terminalreporter.write_line("worst tests:")
    worst = sorted(
        (test for test in data["tests"] if test["findings"]),
        key=lambda test: (-len(test["findings"]), test["nodeId"]),
    )[:5]
    masker = report_masker()  # counts above use the clear ids; a printed node id is masked like the report's
    for test in worst:
        terminalreporter.write_line(f"  {masker.mask_text(test['nodeId'])}: {len(test['findings'])} finding(s)")
    if not worst:
        terminalreporter.write_line("  (none)")
    swallowed_to_show = (
        data["findings"]
        if state.options.verbose
        else [
            f for f in data["findings"] if finding_fails(f, fail_on) or (f["ruleId"] == SWALLOWED and f.get("reason"))
        ]
    )
    _write_swallowed(terminalreporter, swallowed_to_show, owners_of(tests))
    _write_runtime_gate(terminalreporter, data)
    path = config.option.sharpit_report or config.getini("sharpit_report")
    terminalreporter.write_line(f"report: {path}")
    if notes and not state.options.verbose:
        terminalreporter.write_line(f"sharpit: {len(notes)} advisor notes in {path}")
    for warning in data["warnings"]:
        terminalreporter.write_line(f"warning: {warning}")
    if would_fail is not None:
        terminalreporter.write_line(f"sharpit report-only: {would_fail} tests would fail, status {data['status']}")
    _write_coverage(terminalreporter, data, capture_note=_swallowed_capture_note(parts, len(state.missing_workers)))


def _write_runtime_gate(terminalreporter: Any, data: dict[str, Any]) -> None:
    """Each gated kind with all its details: a pass is never shown without what it does not cover."""
    for gate in data.get("runtimeGate", ()):
        told = {"VIOLATION": f" (affected: {gate['affected']})", "NOT_ASSESSED": f" ({gate['reason']})"}
        terminalreporter.write_line(f"runtime gate {gate['kind']}: {gate['status']}{told.get(gate['status'], '')}")
        for line in [*gate["callSites"], *gate["details"]]:
            terminalreporter.write_line(f"  {line}")


def _write_swallowed(
    terminalreporter: Any, findings: list[dict[str, Any]], owners: Mapping[str, str] | None = None
) -> None:
    """List swallowed-exception clauses with their distinct test counts; test-double notes appear when applicable."""
    # location -> test (its owner when its id came masked) -> whether a test double raised it there
    clauses: dict[str, dict[str, bool]] = {}
    reasons: dict[str, dict[str, str]] = {}
    for finding in findings:
        if finding["ruleId"] != SWALLOWED:
            continue
        doubles = clauses.setdefault(finding["target"], {})
        node = (owners or {}).get(finding.get("fingerprint", "")) or finding["testNodeId"]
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


def _write_coverage(terminalreporter: Any, data: dict[str, Any], *, capture_note: str = "") -> None:
    off = [] if data.get("gates", {}).get("secretOutput") else [SECRET_OUTPUT]  # until a value is declared
    # advisors disabled leave no assessed app in the report, so the report alone decides
    try:
        not_ran = unchecked_advisors(data)
        ran = sorted(spec.id for spec in ADVISORS if spec.id not in {*not_ran, TEST_RUNTIME_GATES})
        gates = [gate for gate in GATE_IDS if gate not in off]
        checked = [f"{TEST_RUNTIME_GATES} gates ({', '.join(gates)})"]
        checked.extend(f"{_advisor_name(advisor)} advisor" for advisor in ran)
        unchecked = [_advisor_name(advisor) for advisor in not_ran]
        terminalreporter.write_line(f"sharpit checked: {', '.join(checked)}{capture_note}")
    except Exception:  # noqa: BLE001
        terminalreporter.write_line("sharpit could not list what it checked")
        unchecked = [_advisor_name(spec.id) for spec in ADVISORS if spec.id != TEST_RUNTIME_GATES]
    terminalreporter.write_line(
        "sharpit did not check: "
        f"{'; '.join([', '.join(unchecked), *off])}; routes and SQL your tests did not exercise; "
        "security testing (sharpit does no attack or penetration testing)"
    )


def _advisor_name(advisor: str) -> str:
    return "REST API" if advisor == "rest-api" else advisor


def _would_fail(data: dict[str, Any], fail_on: str, tests: Sequence[TestFacts]) -> int:
    failing = {finding["fingerprint"] for finding in data["findings"] if finding_fails(finding, fail_on)}
    return sum(any(finding["fingerprint"] in failing for finding in test.findings) for test in deciding(tests))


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
