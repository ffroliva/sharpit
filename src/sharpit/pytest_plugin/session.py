"""Session-level entry points for the pytest plugin."""

from __future__ import annotations

import sys
from typing import Any, cast

import pytest

try:
    from pluggy import Result
except ImportError:  # pluggy before the public re-export
    from pluggy._result import Result

from sharpit.engine.masking import more
from sharpit.engine.testsession.facts import PhaseFacts
from sharpit.engine.testsession.partial import partial_run
from sharpit.pytest_plugin import secret_output, swallowed
from sharpit.pytest_plugin.apps import TEST_FILES, reconcile_workers
from sharpit.pytest_plugin.paths import relativize_sql_locations

WORKER_APPS = "sharpit-worker-apps"
APPS_KEY = "sharpit_apps"  # workeroutput: {"names": candidates or None, "snapshot": an installed app was assessed}
MARKER_USAGE_ERROR = "sharpit_marker_usage_error"
UNBOUNDED_READ_LIMITATION = (
    "unbounded-read needs sharpit.install(app): the capture middleware supplies the route and its page size"
)


def _record_unbounded_read_limitation(state: Any) -> None:
    sources = state.sink.facts.sources
    source = next((entry for entry in sources if entry["name"] == "unbounded-read"), None)
    if source is None:
        sources.append(
            {
                "name": "unbounded-read",
                "attached": True,
                "reason": None,
                "limitations": [UNBOUNDED_READ_LIMITATION],
            }
        )
    elif UNBOUNDED_READ_LIMITATION not in source["limitations"]:
        source["limitations"].append(UNBOUNDED_READ_LIMITATION)


def _record_missing_unbounded_read_capture(state: Any) -> None:
    from sharpit.engine import sqla

    if sqla.unbounded_read_capture_limitation_needed():
        _record_unbounded_read_limitation(state)


def register_worker_apps(config: Any) -> None:
    """Hook WorkerApps into this process once (options.resolve runs it from the facade's pytest_configure)."""
    manager = getattr(config, "pluginmanager", None)
    if manager is not None and not manager.has_plugin(WORKER_APPS):
        manager.register(WorkerApps(), WORKER_APPS)


_SECTIONS_BEFORE = pytest.StashKey[int]()  # output sections of the item's earlier attempts


def record_other_phase(test: Any, report: Any) -> None:
    if report.when == "setup":
        test.completed = None  # a rerun reuses the same facts
    if report.skipped:
        test.outcome = "skipped"
    elif report.failed:
        test.outcome = "error"


def record_call_completion(test: Any, report: Any) -> None:
    """Sticky across a test's call reports (one per subtest); read before a sharpit gate rewrites the outcome."""
    test.completed = report.passed and test.completed is not False


def _phase_leaks(item: Any, test: Any, report: Any, canaries: Any) -> list[tuple[str, str]] | None:
    """Record the phase; its declared-secret leaks, or None when the gates do not run for this report."""
    call = report.when == "call"
    if call:
        record_call_completion(test, report)
        test.outcome = report.outcome
    else:
        record_other_phase(test, report)
    if not canaries:
        return [] if call else None
    start = item.stash.get(_SECTIONS_BEFORE, 0)
    if report.when == "teardown":  # the item's sections are what pytest repeats, not what a plugin adds to a report
        item.stash[_SECTIONS_BEFORE] = len(item._report_sections)
    if report.when == "setup" and report.passed:  # the call's report repeats its output
        return None
    found = secret_output.leaks(report, canaries, start)
    return found if call else found or None


def _apply_gate_failures(state: Any, test: Any, report_obj: Any, messages: list[str]) -> None:
    if not messages:
        return
    report_obj.longrepr = f"{report_obj.longrepr}\n" if report_obj.failed else ""
    report_obj.longrepr = f"{report_obj.longrepr}{more(secret_output.shown(state, '\n'.join(messages)))}"
    report_obj.outcome = "failed"
    test.outcome = "failed" if report_obj.when == "call" else "error"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: Any, call: Any) -> Any:
    from sharpit import pytest_plugin

    plugin = cast(Any, pytest_plugin)
    outcome_result = cast(Result[Any], (yield))
    state = plugin._state(item.config)
    report_obj = outcome_result.get_result()
    if state is None:
        return
    try:
        test = state.sink.current_test
        if test is None:
            return
        found = _phase_leaks(item, test, report_obj, state.options.canaries)
        if found is None:
            return
        budget = plugin.budget_for(
            item,
            state.options.max_queries,
            unbounded_read_factor=state.settings.activity_unbounded_read_factor,
            require_reason=state.options.require_reason,
        )
        test.budget = budget
        from sharpit.engine import sqla

        if report_obj.when == "call":
            sqla.apply_relationship_facts(test)
            sqla.apply_unbounded_read_facts(test)
            relativize_sql_locations(test, item.config.rootpath)
        teardown = report_obj.when == "teardown"
        # the call's findings are in its own report already
        reported = {finding["fingerprint"] for finding in test.findings} if teardown else set[str]()
        if found:
            test.phases.setdefault("call", PhaseFacts())  # also when no call ran: a rerun is then a new attempt
            test.phases.setdefault("teardown" if teardown else "call", PhaseFacts()).secret_outputs = found
        findings = plugin.gates.evaluate_test(
            test,
            budget,
            state.settings.activity_n_plus_one_threshold,
            state.dismissed,
            state.dismissed_pairs,
            state.baseline_observed,
        )
        test.findings = [finding.to_dto() for finding in findings]
        for warning in plugin.gates.legacy_dismissal_warnings(test, state.dismissed_pairs):
            if warning not in state.sink.facts.warnings:
                state.sink.facts.warnings.append(warning)
        messages = [
            f"sharpit: {finding.rule_id}: {finding.message}"
            for finding in findings
            if finding.fingerprint not in reported
            and plugin.gates.fails(finding.to_dto())
            and not state.options.report_only
        ]
        _apply_gate_failures(state, test, report_obj, messages)
    except Exception as exc:  # noqa: BLE001
        plugin._record_hook_failure(state.sink, exc)


def pytest_collection_finish(session: Any) -> None:
    from sharpit import pytest_plugin

    state = cast(Any, pytest_plugin)._state(session.config)
    if state is None:
        return
    state.partial_selection = _selected(session.config)
    state.partial_collected = len(getattr(session, "items", ()))
    state.partial_uncollected = bool(getattr(session, "testsfailed", 0))  # so far only collection can have failed
    swallowed.attach_session(session.config, state)


def pytest_deselected(items: list[Any]) -> None:
    if not items:
        return
    from sharpit import pytest_plugin

    state = cast(Any, pytest_plugin)._state(items[0].config)
    if state is not None:
        state.partial_deselected += len(items)


_SELECTING = ("keyword", "markexpr", "lf", "stepwise", "deselect", "ignore", "ignore_glob")


def _selected(config: Any) -> bool:
    """Selection from the parsed options (addopts included), never raw argument text (`-W a::b` is not a node id)."""
    option = getattr(config, "option", None)
    # explicit positional args (files, dirs, node ids) narrow the run; xdist workers always get them from the controller
    explicit = (
        not hasattr(config, "workerinput") and getattr(config, "args_source", None) == pytest.Config.ArgsSource.ARGS
    )
    return explicit or any(getattr(option, name, None) for name in _SELECTING)


def _partial_facts(state: Any, session: Any) -> dict[str, Any]:
    return {
        "deselected": state.partial_deselected,
        "selection": state.partial_selection or _selected(session.config),
        "uncollected": state.partial_uncollected,
        "collected": state.partial_collected,
        "run": state.partial_run_count,
        "interrupted": getattr(session, "exitstatus", 0) == int(pytest.ExitCode.INTERRUPTED),
        # -x/--maxfail alone is not partial: `stopped` (shouldfail) records an actual early stop
        "stopped": bool(getattr(session, "shouldstop", False) or getattr(session, "shouldfail", False)),
    }


def record_runtime_gate(facts: Any, sink: Any) -> None:
    """What the runtime gate read in this process, for a session that asked for it."""
    if sink.runtime_gate is not None:
        facts.runtime_gate = sink.runtime_gate.facts()


def _finish_worker(plugin: Any, state: Any, session: Any, local_partial: dict[str, Any]) -> None:
    try:
        record_runtime_gate(plugin._final_facts(state), state.sink)
    except Exception as exc:  # noqa: BLE001
        plugin._record_hook_failure(state.sink, exc)
    plugin._advisors(state)
    try:
        secret_output.keep_identities(state, state.sink.facts)
        sent: dict[str, Any] = {"sharpit": state.sink.facts.to_json()}
        sent["sharpit_partial"] = {k: v for k, v in local_partial.items() if k not in {"collected", "run"}}
        names = getattr(state, "autodetected", None)
        snapshot = names is None and state.options.advisors and not state.options.app
        sent[APPS_KEY] = {"names": names, "snapshot": snapshot}
        session.config.workeroutput.update(secret_output.shown(state, sent))
    except Exception as exc:  # noqa: BLE001
        plugin._record_hook_failure(state.sink, exc)


def _finish_controller(plugin: Any, state: Any, session: Any, exitstatus: int, local_partial: dict[str, Any]) -> None:
    state.partial = partial_run(state.worker_partial_facts or [], local_partial)
    names = getattr(state, "autodetected", None)
    if names is not None and state.parts:
        snapshot = getattr(state, "autodetect_snapshot", False)
        try:
            reconcile_workers(state.parts, names, state.options.require_app, snapshot)
        except Exception as exc:  # noqa: BLE001
            plugin._record_hook_failure(state.sink, exc)
        if snapshot:  # an installed app was assessed: autodetect did not decide anything
            state.autodetected = None
    plugin._write_report(state, session, exitstatus)


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    from sharpit import pytest_plugin

    plugin = cast(Any, pytest_plugin)
    state = None
    try:
        state = plugin._state(session.config)
    except Exception as exc:  # noqa: BLE001
        fallback = plugin._active_state
        if fallback is not None:
            plugin._record_hook_failure(fallback.sink, exc)
        return
    if state is None:
        return
    _record_missing_unbounded_read_capture(state)
    swallowed.detach_session(state)
    worker = hasattr(session.config, "workerinput")
    if (marker_error := state.marker_usage_error) is not None:
        if worker:
            session.config.workeroutput[MARKER_USAGE_ERROR] = marker_error
        elif exitstatus != pytest.ExitCode.USAGE_ERROR:
            # xdist does not forward the worker's UsageError or its exit status.
            session.exitstatus = pytest.ExitCode.USAGE_ERROR
            sys.stderr.write(f"ERROR: {more(marker_error)}\n")
        return
    if exitstatus == pytest.ExitCode.USAGE_ERROR:  # pytest's own usage errors (-m, -k, paths): no run, no report
        return
    state.test_files = _test_files(session.config)
    local_partial = _partial_facts(state, session)
    if worker:
        _finish_worker(plugin, state, session, local_partial)
        return
    _finish_controller(plugin, state, session, exitstatus, local_partial)


def _test_files(config: Any) -> tuple[str, ...]:
    try:
        return tuple(config.getini("python_files")) or TEST_FILES
    except (ValueError, KeyError):
        return TEST_FILES


class WorkerApps:
    """Controller-side xdist hook: unions the workers' autodetect candidates (registered by register_worker_apps)."""

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        from sharpit import pytest_plugin

        state = cast(Any, pytest_plugin)._state(node.config)
        shipped = getattr(node, "workeroutput", {}).get(APPS_KEY)
        partial = getattr(node, "workeroutput", {}).get("sharpit_partial")
        if state is not None and isinstance(partial, dict) and state.worker_partial_facts is not None:
            state.worker_partial_facts.append(partial)
        if state is None or error is not None or not isinstance(shipped, dict):
            return
        if cast("dict[str, Any]", shipped).get("snapshot"):
            state.autodetect_snapshot = True
        if (names := cast("dict[str, Any]", shipped).get("names")) is not None:
            state.autodetected = sorted({*(getattr(state, "autodetected", None) or []), *names})
