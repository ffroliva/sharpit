"""REST API advisor service (port of BootUI ``RestApiScanner.scan``/``lastReport`` and ``RestApiController``).

``RestApiService`` is the shared advisor scan core (``engine/advisors/scan.py``) over the REST API rules: single-flight
scans, the cached report, paging and dismissals live there. ``assess()`` is the same evaluation as an ``AdvisorRun``
(0.3.0 spec §5.5), pure, for callers with no console (the pytest plugin). Violation strings, targets and limitations
are masked before they are kept.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sharpit.engine.advisors.changes import Coverage
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.advisors.findings import AdvisorRun, Finding
from sharpit.engine.advisors.report import evidence
from sharpit.engine.advisors.rules import Severity
from sharpit.engine.advisors.scan import AdvisorScan, Evaluation, ScanSpec, Scope, mask
from sharpit.engine.appsource import LAUNCHER_BASE_PACKAGE_LIMITATION, SourceIndex
from sharpit.engine.collectors.restapi import exposure, report, rules_errors
from sharpit.engine.collectors.restapi.error_contract import ErrorContractEntry, entries
from sharpit.engine.collectors.restapi.rules import (
    RULES,
    application_routes,
    evaluate,
)
from sharpit.engine.masking import Masker
from sharpit.engine.singleflight import SingleFlight
from sharpit.engine.spi import ApiModel, is_opaque_mount_limitation

ADVISOR = "rest-api"
OPERATION = f"{ADVISOR}-scan"
DEFAULT_FAIL_ON: Severity = "HIGH"
RULE_ERROR = "rule evaluation: required REST API evidence was unavailable."


@dataclass(frozen=True)
class _Evaluation:
    """One pass of the rules over a model: everything masked, nothing dismissed."""

    status: str  # SCANNED | PARTIAL
    routes: int
    modules: list[str]
    limitations: list[str]
    evaluated: tuple[str, ...]  # ids of the rules that ran to completion
    findings: tuple[Finding, ...]
    evidence: dict[str, Any]
    skip_reasons: Mapping[str, str]
    skipped: tuple[str, ...] = ()  # ids counted as SKIPPED results
    blocking: tuple[str, ...] = ()  # sharpit could not read the app or a rule threw: the gate cannot tell a clean run
    exposure: dict[str, Any] | None = None
    concluded: tuple[str, ...] = ()  # evaluated rules that saw everything they judge


def _evaluate(
    model: ApiModel,
    masker: Masker,
    index: SourceIndex | None = None,
    *,
    extra_action_words: tuple[str, ...] = (),
    ignored_words: tuple[str, ...] = (),
    naming_configuration_warnings: tuple[str, ...] = (),
) -> _Evaluation:
    routes = application_routes(model.routes)
    limitations = [mask(masker, item) for item in model.limitations]
    limitations.extend(mask(masker, warning) for warning in naming_configuration_warnings)
    modules = sorted({r.handler.partition(":")[0] for r in routes})
    findings: list[Finding] = []
    evaluated: list[str] = []
    errored: set[str] = set()
    contract: Sequence[ErrorContractEntry] = ()
    if routes:  # BootUI: no controllers -> no rule is evaluated
        contract = entries(model, index) if model.error_handlers else ()
        raw, errored = evaluate(
            routes,
            model.exception_handlers,
            error_contract=contract,
            extra_action_words=extra_action_words,
            ignored_words=ignored_words,
        )
        for rule in RULES:
            if rule.id in errored:
                continue
            evaluated.append(rule.id)
            findings.extend(
                Finding(rule.id, ADVISOR, rule.severity, mask(masker, v.target), mask(masker, v.message))
                for v in raw.get(rule.id, ())
            )
    if index is not None:  # never blocking; only the error rules read the source, so only they need all of it
        limitations.extend(
            mask(masker, item) for item in index.limitations if contract or item == LAUNCHER_BASE_PACKAGE_LIMITATION
        )
    blocking = [mask(masker, item) for item in model.limitations if not is_opaque_mount_limitation(item)]
    concluded = () if blocking else _concluded(evaluated, contract)
    if errored:  # BootUI: a rule that throws is skipped and the report is PARTIAL
        limitations.append(RULE_ERROR)
        blocking.append(RULE_ERROR)
    return _Evaluation(
        "PARTIAL" if limitations else "SCANNED",
        len(routes),
        modules,
        limitations,
        tuple(evaluated),
        tuple(findings),
        evidence(bool(routes), not limitations, limitations),  # no routes and no limitation: confirmed empty
        {},
        (),
        tuple(blocking),
        concluded=concluded,
    )


def _concluded(evaluated: Sequence[str], contract: Sequence[ErrorContractEntry]) -> tuple[str, ...]:
    """The evaluated rules whose silence means there is nothing to find. An opaque mount is the app's shape and hides
    no route that was read; an error handler with an unknown status, body or headers leaves the error rules that
    judge them open."""
    return tuple(
        rule_id
        for rule_id in evaluated
        if rule_id not in rules_errors.CHECKS or rules_errors.concludes(rule_id, contract)
    )


def _run(
    done: _Evaluation,
    dismissed: Collection[str],
    fail_on: Severity,
    app: str | None,
    dismissed_pairs: Collection[tuple[str, str]] = (),
    baseline: Mapping[str, int | None] | None = None,
) -> AdvisorRun:
    findings = tuple(
        replace(f, dismissed=True)
        if f.rule_id in dismissed
        or f.fingerprint in dismissed
        or (f.rule_id, f.identity or f.target) in dismissed_pairs
        else f
        for f in done.findings
    )
    if baseline is not None:
        findings = tuple(
            replace(
                finding,
                baseline_state=(
                    "existing"
                    if finding.fingerprint in baseline
                    and (baseline[finding.fingerprint] is None or finding.observed is None)
                    else "existing"
                    if finding.fingerprint in baseline
                    else "new"
                ),
            )
            for finding in findings
        )
    # only an opaque mount is the app's shape; an unread router or handler, or a rule that threw, is sharpit failing
    # to assess (safety model 5): the report stays PARTIAL (BootUI), the gate stays UNKNOWN
    status = "ERROR" if done.blocking else done.status
    why = done.blocking[0] if done.blocking else None
    return AdvisorRun.of(ADVISOR, findings, done.evidence, scan_status=status, fail_on=fail_on, app=app, reason=why)


def assess(
    model: ApiModel,
    masker: Masker,
    *,
    fail_on: Severity = DEFAULT_FAIL_ON,
    app: str | None = None,
    dismissed: Collection[str] = (),
    dismissed_pairs: Collection[tuple[str, str]] = (),
    baseline: Mapping[str, int | None] | None = None,
    index: SourceIndex | None = None,
    extra_action_words: tuple[str, ...] = (),
    ignored_words: tuple[str, ...] = (),
    naming_configuration_warnings: tuple[str, ...] = (),
) -> AdvisorRun:
    """Pure: the REST API rules over ``model`` as an ``AdvisorRun`` (no lock, no cache; used by the pytest plugin)."""
    done = _evaluate(
        model,
        masker,
        index,
        extra_action_words=extra_action_words,
        ignored_words=ignored_words,
        naming_configuration_warnings=naming_configuration_warnings,
    )
    return _run(done, dismissed, fail_on, app, dismissed_pairs, baseline)


def _scope(done: Evaluation | None) -> Scope:
    rest: _Evaluation | None = done.detail if done else None
    modules = rest.modules if rest else []
    return Scope(
        {"basePackages": sorted({m.partition(".")[0] for m in modules})},
        {"controllersAnalyzed": len(modules), "handlersAnalyzed": rest.routes if rest else 0},
    )


def _scan_evaluation(
    model: ApiModel,
    masker: Masker,
    index: SourceIndex | None,
    extra_action_words: tuple[str, ...] = (),
    ignored_words: tuple[str, ...] = (),
    naming_configuration_warnings: tuple[str, ...] = (),
) -> Evaluation:
    done = _evaluate(
        model,
        masker,
        index,
        extra_action_words=extra_action_words,
        ignored_words=ignored_words,
        naming_configuration_warnings=naming_configuration_warnings,
    )
    done = replace(done, exposure=exposure.collect(model).to_dto())
    if done.limitations:
        message = report.incomplete_message(done.limitations)
    elif done.routes:
        message = report.scanned_message(len(done.modules), done.routes)
    else:
        message = report.NO_ROUTES_MESSAGE
    coverage = Coverage.of(done.concluded, done.limitations)
    return Evaluation(
        done.status, message, done.evaluated, done.findings, done.evidence, done, done.skipped, coverage=coverage
    )


SPEC = ScanSpec(ADVISOR, report.ANALYZER, report.DISCLAIMER, report.NOT_SCANNED_MESSAGE)


def _extra_sections(done: Evaluation | None) -> Mapping[str, Any]:
    detail = done.detail if done is not None else None
    inventory = detail.exposure if isinstance(detail, _Evaluation) else None
    return {"exposure": inventory if inventory is not None else exposure.not_scanned()}


class RestApiService(AdvisorScan):
    """The REST API advisor on the shared scan core."""

    def __init__(
        self,
        model: Callable[[], ApiModel],
        dismissals: DismissalStore,
        masker: Masker,
        single_flight: SingleFlight,
        *,
        max_retained: int,
        index: Callable[[], SourceIndex | None] = lambda: None,
        extra_action_words: tuple[str, ...] = (),
        ignored_words: tuple[str, ...] = (),
        naming_configuration_warnings: tuple[str, ...] = (),
    ) -> None:
        super().__init__(
            SPEC,
            RULES,
            lambda _request: _scan_evaluation(
                model(),
                masker,
                index(),
                extra_action_words,
                ignored_words,
                naming_configuration_warnings,
            ),
            scope=_scope,
            extra_sections=_extra_sections,
            dismissals=dismissals,
            masker=masker,
            single_flight=single_flight,
            max_retained=max_retained,
        )
