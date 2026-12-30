"""Session report serialization and exit-status calculation."""

from __future__ import annotations

import hashlib
import sys
import time
from collections.abc import Mapping, Sequence
from typing import Any, cast

import pytest

from sharpit import __version__
from sharpit.engine.advisors.findings import assessed_in_part
from sharpit.engine.masking import more
from sharpit.engine.outgoing import outgoing
from sharpit.engine.sources import sqlite
from sharpit.engine.testsession import baseline as baseline_io
from sharpit.engine.testsession import gates, outcome, report, sarif
from sharpit.engine.testsession.facts import TestFacts, finding_from
from sharpit.engine.testsession.finish import HOOK_FAILURE_PREFIX, GateOptions, finish, masked_report
from sharpit.engine.testsession.sink import report_masker
from sharpit.pytest_plugin import secret_output
from sharpit.pytest_plugin.session import record_runtime_gate


def write_report(state: Any, session: Any, exitstatus: int) -> None:
    from sharpit import pytest_plugin

    plugin = cast(Any, pytest_plugin)
    sink = state.sink
    try:
        facts = plugin._final_facts(state)  # forced app snapshot precedes advisor assessment
        parts = _report_parts(plugin, session, state, facts)
        warnings = list(sink.facts.warnings)
        if (
            state.options.baseline
            and not state.settings.identity_key
            and sink.masker.identity_key is not None
            and any(part.sqlite_seen for part in parts)
        ):
            warnings.append(
                "SQLite baseline fingerprints use a local identity key and may differ across machines; "
                "set SHARPIT_IDENTITY_KEY in CI to a shared key."
            )
        data, _status, _reasons = finish(
            parts,
            state.missing_workers,
            options=GateOptions(
                state.options.max_queries,
                state.settings.activity_n_plus_one_threshold,
                state.options.fail_on,
                state.options.allow_unknown,
                state.options.max_unattributed,
                state.options.advisors,
                report_only=state.options.report_only,
                http_headers=state.options.http_required_headers,
                http_statuses=state.options.http_expected_statuses,
                partial_run=state.partial,
                baseline=None if state.baseline_observed is None else frozenset(state.baseline_observed),
                secret_output=bool(state.options.canaries),
                runtime_gate=state.options.runtime_gate,
            ),
            version=__version__,
            now_ms=time.time_ns() // 1_000_000,
            warnings=warnings,
        )
        tests = [test for part in parts for test in part.tests]
        _apply_baseline(state, data, tests)
        _record_baseline_failure(state, data)
        _write_sarif(state, data, sink.masker)  # before the report, so a write failure is in it
        write_report_files(state, data)
        refusal = _baseline_refusal(state, data, exitstatus, tests)
        if refusal and exitstatus == 0:
            raise secret_output.usage_error(refusal, state.options.canaries)
        if refusal:  # said here, as pytest prints no summary after an internal error, and its status is kept
            sys.stderr.write(f"ERROR: {more(secret_output.shown(state, refusal))}\n")
        elif not _write_baseline(state, data, tests):  # last, so that no other failed write follows a replaced baseline
            _write_sarif(state, data, sink.masker)
            write_report_files(state, data)
        if exitstatus == 0 and outcome.exit_fails(
            data["status"],
            _allows_unknown(state, data),
            report_only=state.options.report_only,
            unknown_reasons=data["unknownReasons"],
        ):
            session.exitstatus = 1
        session._sharpit_report = data
        session.config._sharpit_report = data
    except pytest.UsageError:
        raise
    except Exception as exc:  # noqa: BLE001
        plugin._record_hook_failure(sink, exc)
        if exitstatus == 0:
            session.exitstatus = 1


def write_report_files(state: Any, data: dict[str, Any]) -> None:
    """The JSON and JUnit reports, written from one masked copy: every report file goes through here."""
    written = outgoing(secret_output.shown(state, masked_report(data)), report_masker())
    report.write_json(state.options.report, written)
    if state.options.junit:
        report.write_junit(state.options.junit, written, allow_unknown=_allows_unknown(state, data))


def _report_parts(plugin: Any, session: Any, state: Any, facts: Any) -> list[Any]:
    if plugin._xdist_controller(session.config, state):
        return state.parts
    record_runtime_gate(facts, state.sink)
    plugin._advisors(state)
    return [facts]


def _has_gap(advisor: dict[str, Any]) -> bool:
    return any(app["evidence"].get("coverageComplete") is False for app in advisor["apps"])


def _assessed_in_full(advisor: dict[str, Any]) -> bool:
    """Only an advisor that read the whole app can say a baselined entry is gone, whatever its status."""
    return advisor["status"] in {"PASSED", "FAILED"} and advisor["reason"] is None and not _has_gap(advisor)


def _assessed_only_in_part(advisor: dict[str, Any]) -> bool:
    return advisor["status"] == "PARTIAL" or any(
        assessed_in_part(str(app["status"]), app.get("reason"), app["evidence"]) for app in advisor["apps"]
    )


# the rules fed by SQL capture: a statement on a connection sharpit did not trace reaches none of them
_SQL_RULES = (gates.MAX_QUERIES, gates.N_PLUS_ONE, gates.UNBOUNDED_READ)
_SQLITE_EVIDENCE = (sqlite.FACTORY_PASSED_THROUGH, sqlite.EARLY_CONNECTIONS, sqlite.COUNT_FAILED)


def _limited(data: dict[str, Any], name: str, suffix: str = "") -> bool:
    source = next((s for s in data["sources"] if s["name"] == name), None)
    return source is not None and any(str(x).endswith(suffix) for x in source["limitations"])


def _incomplete_rules(data: dict[str, Any]) -> tuple[str, ...]:
    """The rules whose silence proves nothing in this run: all when capture was lost, the SQL ones when the sqlite3
    source recorded evidence of untraced SQL in this run.

    Only evidence counts: the sqlalchemy note on driver calls outside SQLAlchemy is listed whenever the driver module
    is loaded, so it is a documented limitation, not a sign that this run lost a statement.
    """
    if data["unknownReasons"] or any(w.startswith(HOOK_FAILURE_PREFIX) for w in data["warnings"]):
        return gates.GATE_IDS
    if any(_limited(data, "sqlite3", note) for note in _SQLITE_EVIDENCE):
        return _SQL_RULES
    return (gates.UNBOUNDED_READ,) if _limited(data, "unbounded-read") else ()


def _apply_baseline(state: Any, data: dict[str, Any], tests: Sequence[TestFacts] = ()) -> None:
    if state.baseline_data is None:
        return
    ran = {"test-runtime"} | {a["advisor"] for a in data["advisors"] if _assessed_in_full(a)}
    in_part = {a["advisor"] for a in data["advisors"] if _assessed_only_in_part(a)}
    comparison = baseline_io.compare(
        [finding_from(finding) for finding in data["findings"]],
        state.baseline_data,
        partial=state.partial,
        ran=ran,
        in_part=in_part,
        tests=tests,
        incomplete=_incomplete_rules(data),
        declared=[label for label, _ in state.options.canaries],
    )
    state.baseline_carried = comparison.carried
    by_fingerprint = {finding.fingerprint: finding for finding in comparison.findings}
    data["findings"] = [
        {**finding, "baselineState": by_fingerprint[finding["fingerprint"]].baseline_state}
        for finding in data["findings"]
    ]
    for advisor in data["advisors"]:
        advisor["findings"] = [
            {**finding, "baselineState": by_fingerprint[finding["fingerprint"]].baseline_state}
            for finding in advisor["findings"]
        ]
    data["baseline"] = {
        "path": str(state.options.baseline),
        "sha256": hashlib.sha256(state.baseline_data.raw).hexdigest(),
        "existing": sum(f.baseline_state == "existing" for f in comparison.findings),
        "new": sum(f.baseline_state == "new" for f in comparison.findings),
        "fixed": None if comparison.fixed is None else len(comparison.fixed),
        "fixedReason": comparison.fixed_reason,
        "inconclusive": None if state.partial else len(comparison.inconclusive),
        "inconclusiveFindings": None
        if state.partial
        else [{"fingerprint": entry.fingerprint, "reason": reason} for entry, reason in comparison.inconclusive],
    }


def _unusable_baselines(state: Any, data: Mapping[str, Any]) -> list[str]:
    """Why a process could not read the baseline. Under xdist the controller's own sources are not in the report."""
    sources = [*state.sink.facts.sources, *data["sources"]]
    found = [source["reason"] for source in sources if source["name"] == "baseline" and not source["attached"]]
    return list(dict.fromkeys(found))


def _record_baseline_failure(state: Any, data: dict[str, Any]) -> None:
    """The run says why it failed."""
    for reason in _unusable_baselines(state, data):
        _unknown(data, reason)


def _allows_unknown(state: Any, data: Mapping[str, Any]) -> bool:
    """``--sharpit-allow-unknown``, except for a named baseline that some process of the run could not read: without
    it every accepted finding is neither accepted nor new, so the run ends as an error. Nor does it cover a runtime gate
    that was not assessed: the run was told to fail on what the gate could not tell."""
    failed = _unusable_baselines(state, data)
    not_assessed = any(gate["status"] == "NOT_ASSESSED" for gate in data.get("runtimeGate", ()))
    return state.options.allow_unknown and not failed and not not_assessed


_ENDED = (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED)


def _baseline_refusal(state: Any, data: dict[str, Any], exitstatus: int, tests: Sequence[TestFacts]) -> str | None:
    if not state.options.write_baseline:
        return None
    # a test without an outcome was cut off: ``pytest.exit(returncode=0)`` ends a run with the status of a clean one
    if state.partial or exitstatus not in _ENDED or any(test.outcome is None for test in tests):
        return "sharpit: refusing to write baseline: partial run"
    if data["unknownReasons"]:
        reasons = state.sink.masker.mask_text("; ".join(data["unknownReasons"]))
        return f"sharpit: refusing to write baseline: unknown reasons are present: {reasons}"
    return None


def _write_sarif(state: Any, data: dict[str, Any], masker: Any) -> None:
    if not state.options.sarif:
        return
    try:
        shown, unusable = secret_output.shown(state, (data, _unusable_baselines(state, data)))
        sarif.write_sarif(state.options.sarif, shown, masker, unusable)
    except OSError as exc:
        _unknown(data, f"SARIF write failed: {exc}")


def _unknown(data: dict[str, Any], reason: str) -> None:
    """A failure found after the gates ran: the run is unknown, and the report and terminal say why."""
    if reason not in data["unknownReasons"]:
        data["unknownReasons"].append(reason)
    data["warnings"].append(reason)  # the terminal summary prints warnings
    if data["status"] == "pass":
        data["status"] = "unknown"
        data["statusReasons"] = list(data["unknownReasons"])


def _write_baseline(state: Any, data: dict[str, Any], tests: Sequence[TestFacts]) -> bool:
    """Whether nothing failed; a failure is added to the report."""
    if not state.options.write_baseline:
        return True
    try:
        baseline_io.write(
            state.options.write_baseline,
            [finding_from(finding) for finding in data["findings"]],
            state.baseline_carried,
            owners=baseline_io.owners_of(tests),
            redact=lambda payload: secret_output.shown(state, payload),
        )
    except (OSError, ValueError) as exc:
        _unknown(data, f"baseline write failed: {exc}")
        return False
    return True
