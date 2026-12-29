"""Framework-free assembly of the final pytest session report."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from sharpit.engine.advisors import http_security
from sharpit.engine.advisors.http_security import HeaderExpectation, StatusExpectation
from sharpit.engine.testsession import outcome, report
from sharpit.engine.testsession.facts import SessionFacts
from sharpit.engine.testsession.sink import HOOK_FAILURE_WARNING, report_masker

if TYPE_CHECKING:
    from sharpit.engine.testsession.runtime_gate import GateResult

HOOK_FAILURE_PREFIX = HOOK_FAILURE_WARNING.partition("{")[0]


@dataclass(frozen=True)
class GateOptions:
    max_queries: int | None
    activity_n_plus_one_threshold: int
    fail_on: str
    allow_unknown: bool
    max_unattributed: float
    advisors_enabled: bool
    report_only: bool = False
    http_headers: tuple[HeaderExpectation, ...] = ()
    http_statuses: tuple[StatusExpectation, ...] = ()
    partial_run: bool = False
    baseline: frozenset[str] | None = None  # fingerprints of the baseline in use; None: no baseline
    secret_output: bool = False
    runtime_gate: tuple[str, ...] = ()  # the kinds the run asked for


def _add_http_security(
    merged: outcome.MergedFacts, parts: Sequence[SessionFacts], missing: Sequence[str], options: GateOptions
) -> None:
    """Evaluate the configured HTTP expectations once, over every worker's merged facts (never per worker)."""
    if not options.advisors_enabled:
        return
    run = http_security.evaluate(
        options.http_headers,
        options.http_statuses,
        merged.tests,
        unassociated=[part.http_unassociated for part in parts],
        partial_run=options.partial_run,
        missing_workers=missing,
        fail_on=options.fail_on,
        baseline=options.baseline,
    )
    if run is None:
        return
    masker = report_masker()  # a configured route is text the host wrote: it is masked like any report string
    run = replace(
        run,
        findings=tuple(
            replace(f, target=masker.mask_text(f.target) or "", message=masker.mask_text(f.message) or "")
            for f in run.findings
        ),
    )
    merged.advisor_runs.append(run)
    known = {finding["fingerprint"] for finding in merged.findings}
    merged.findings.extend(f.to_dto() for f in run.findings if f.fingerprint not in known)


def _add_controller_failure(merged: outcome.MergedFacts, warnings: Sequence[str]) -> None:
    """A hook failure of the process writing the report: named for the xdist controller, which is no part."""
    failure = next((w for w in warnings if w.startswith(HOOK_FAILURE_PREFIX)), None)
    if failure is None:
        return
    if not any(source["name"] == "pytest-plugin" for source in merged.sources):
        merged.sources.append({"name": "pytest-plugin", "attached": False, "reason": failure, "limitations": []})
    if ("pytest-plugin", "master") not in merged.unattached:  # a serial run's sink is its part and named itself
        merged.unattached.append(("pytest-plugin", "controller"))


def finish(
    parts: Sequence[SessionFacts],
    missing: Sequence[str],
    *,
    options: GateOptions,
    version: str,
    now_ms: int,
    warnings: Sequence[str],
) -> tuple[dict[str, Any], str, list[str]]:
    """Merge run facts and render the report without depending on pytest or adapter state."""
    merged = outcome.merge(parts, missing, fail_on=options.fail_on)
    _add_http_security(merged, parts, missing, options)
    if options.runtime_gate:
        from sharpit.engine.testsession.gate_apps import judge_session

        sent = [part.runtime_gate for part in parts]  # merged first, then judged once
        merged = replace(merged, runtime_gate=judge_session(options.runtime_gate, sent, len(missing)))
    masker = report_masker()  # an accepted finding's reason is text the test author wrote, masked like target/message
    for finding in merged.findings:
        if finding.get("reason"):
            finding["reason"] = masker.mask_text(finding["reason"]) or ""
    for warning in warnings:
        if warning not in merged.warnings:
            merged.warnings.append(warning)
    _add_controller_failure(merged, warnings)
    session = outcome.session_status(
        merged,
        allow_unknown=options.allow_unknown,
        max_unattributed=options.max_unattributed,
        advisors_enabled=options.advisors_enabled,
        fail_on=options.fail_on,
    )
    status = session.status
    reasons = session.fail_reasons or session.unknown_reasons
    data = report.render(
        merged,
        status,
        reasons,
        gates={
            "maxQueriesPerTest": options.max_queries,
            "nPlusOneThreshold": options.activity_n_plus_one_threshold,
            "failOnSeverity": options.fail_on,
            "allowUnknown": options.allow_unknown,
            "maxUnattributedPercent": options.max_unattributed,
            "secretOutput": options.secret_output,
        },
        version=version,
        now_ms=now_ms,
        advisors_enabled=options.advisors_enabled,
        mode="report-only" if options.report_only else "gate",
        unknown_reasons=session.unknown_reasons,
    )
    if options.runtime_gate:
        data["runtimeGate"] = [runtime_gate_dto(result) for result in merged.runtime_gate]
    return data, status, reasons


def runtime_gate_dto(result: GateResult) -> dict[str, Any]:
    return {
        "kind": result.kind,
        "status": result.status,
        "reason": result.reason,
        "affected": result.affected,
        "callSites": list(result.call_sites),
        "details": list(result.details),
    }


# `reason` is masked in memory in finish on purpose; node text is masked only at write time, so counts see clear ids
_NODE_TEXT = ("target", "message", "testNodeId")  # a gate finding's target and message can hold its node id


def masked_report(data: dict[str, Any]) -> dict[str, Any]:
    """A copy of the report for a file, with node ids masked as the SARIF writer masks them: a node id carries
    parametrize values. The report in memory keeps the clear ids, which tell apart tests whose masked ids are equal."""
    masker = report_masker()

    def finding(dto: dict[str, Any]) -> dict[str, Any]:
        return {**dto, **{key: masker.mask_text(dto[key]) or "" for key in _NODE_TEXT if dto.get(key)}}

    return {
        **data,
        "tests": [{**test, "nodeId": masker.mask_text(test["nodeId"]) or ""} for test in data["tests"]],
        "findings": [finding(dto) for dto in data["findings"]],
        "advisors": [
            {**advisor, "findings": [finding(dto) for dto in advisor["findings"]]} for advisor in data["advisors"]
        ],
    }
