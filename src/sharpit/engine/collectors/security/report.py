"""``SecurityReport`` (port of BootUI ``SecurityScanner``): the rule registry, one scan's evaluation and the service.

The service is the shared advisor scan core (``engine/advisors/scan.py``): single-flight scans, the cached report,
paging and dismissals live there. Nothing is read before the first explicit scan; a GET renders the cached dict.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from typing import Any

from sharpit.engine import appsource
from sharpit.engine.activation import active_profiles
from sharpit.engine.advisors.changes import ALL_SCOPES, Coverage
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.advisors.findings import Finding
from sharpit.engine.advisors.report import evidence
from sharpit.engine.advisors.rules import RuleDefinition, RuleResult
from sharpit.engine.advisors.scan import AdvisorScan, Evaluation, ScanSpec, Scope
from sharpit.engine.collectors.security import (
    ADVISOR,
    Inputs,
    PartialViolations,
    SecurityRule,
    Unknown,
    View,
    Violation,
    rules_ai,
    rules_auth,
    rules_config,
    rules_source,
    rules_transport,
)
from sharpit.engine.collectors.security.static_analysis import (
    LIMITATION_TEXT,
    RULE_ID,
    Inspection,
    State,
    StaticSecurityAnalysisDetector,
    StaticSecurityAnalysisRule,
)
from sharpit.engine.masking import Masker
from sharpit.engine.singleflight import SingleFlight
from sharpit.engine.spi import (
    NOT_FASTAPI,
    SECURITY_ADVISOR_DISABLED_MESSAGE,
    SecurityChain,
    SecurityFacts,
    SecurityModel,
    is_opaque_mount_limitation,
)
from sharpit.settings import SharpitSettings

ANALYZER = "sharpit FastAPI Security Advisor"
DISCLAIMER = (
    "Heuristic FastAPI security rules run against the host application's middleware stacks, security dependencies"
    " and source only. These checks are review prompts, not verdicts, and should be validated against the"
    " application's threat model."
)
STATIC_ANALYZER = "sharpit Static Security Advisor"
STATIC_DISCLAIMER = (
    "This limited check inspects local analyzer configuration only. It does not assess runtime security or verify"
    " that a configured analyzer ran."
)
NOT_SCANNED_MESSAGE = (
    "Security Advisor has not run yet. Run security checks in the panel, or call security_scan (sharpit security"
    " scan), to inspect the middleware stacks."
)

DISABLED_MESSAGE = SECURITY_ADVISOR_DISABLED_MESSAGE
PARTIAL_TAIL = " Unsupported or incomplete evidence remains unknown; skipped checks are not security passes."
WEBSOCKET_ORIGIN_LIMITATION = (
    "WebSocket origin policy coverage is incomplete: only supported, already-held native declarations are inspected; "
    "unexposed policies, custom interceptors, authentication and actual handshake acceptance are not assessed."
)
FRAMEWORK_LOGGERS = ("fastapi", "starlette", "uvicorn", "sqlalchemy.engine")

RULES: tuple[SecurityRule, ...] = (
    *rules_source.RULES,
    *rules_auth.RULES,
    *rules_transport.RULES,
    *rules_config.RULES,
    *rules_ai.RULES,
)


def check(rule_id: str, inputs: Inputs) -> list[Violation]:
    """One rule over ``inputs`` (tests and callers that need a single rule); an unknown id or outcome finds nothing."""
    found = next((r for r in RULES if r.definition.id == rule_id), None)
    if found is None:
        return []
    outcome = found.check(inputs)
    return outcome if isinstance(outcome, list) else []


@dataclass(frozen=True)
class _Done:
    """What the scope and extra-section hooks read from one scan."""

    chains: tuple[str, ...]  # each middleware stack's matcher description
    errors: tuple[RuleDefinition, ...] = ()  # rules whose evaluation raised
    skip_reasons: Mapping[str, str] = field(default_factory=dict[str, str])


def _matcher(chain: SecurityChain) -> str:
    return "any request" if chain.prefix is None else f"{chain.prefix}/**"


def _scope(done: Evaluation | None) -> Scope:
    chains: tuple[str, ...] = done.detail.chains if done is not None and isinstance(done.detail, _Done) else ()
    return Scope({"filterChains": list(chains)}, {"filterChainsAnalyzed": len(chains)})


def _error_result(definition: RuleDefinition) -> dict[str, Any]:
    values = {f.name: getattr(definition, f.name) for f in fields(RuleDefinition)}
    return RuleResult(**values, status="ERROR").to_dto()


def _extra(done: Evaluation | None) -> Mapping[str, Any]:
    errors = done.detail.errors if done is not None and isinstance(done.detail, _Done) else ()
    return {"analysisErrors": [_error_result(d) for d in sorted(errors, key=lambda d: d.id)]}


def _limitations(inputs: Inputs) -> list[str]:
    found = [*inputs.model.limitations, *inputs.facts.limitations]
    if inputs.facts.websocket_routes_present:
        found.append(WEBSOCKET_ORIGIN_LIMITATION)
    source = [*inputs.limitations, *(inputs.source.limitations if inputs.source is not None else ())]
    if inputs.source is None and not source:
        source = ["not read"]
    return found + [f"application source: {item}" for item in source]


def _message(chains: int, limitations: list[str]) -> str:
    message = f"Security Advisor completed against {chains} middleware stack" + ("." if chains == 1 else "s.")
    if limitations:
        tail = "; ".join(limitations)
        if not tail.endswith("."):
            tail += "."
        message += " Some configuration remains unobserved: " + tail + PARTIAL_TAIL
    return message


_STATIC_ONLY: dict[State, tuple[str | None, tuple[str, ...], tuple[Finding, ...]]] = {
    # message, rules evaluated, findings, per inspection state, when no FastAPI security surface was read
    State.NOT_APPLICABLE: (None, (), ()),
    State.CONFIGURED: (
        "A recognized static analyzer is declared locally, but no FastAPI application was found to inspect."
        " sharpit does not verify analyzer execution.",
        (RULE_ID,),
        (),
    ),
    State.NOT_CONFIGURED: (
        "No FastAPI application was found to inspect. No local static analyzer declaration was found.",
        (RULE_ID,),
        (StaticSecurityAnalysisRule.finding(),),
    ),
    State.INDETERMINATE: (
        "No FastAPI application was found to inspect, and local static analyzer declarations could not be assessed.",
        (),
        (),
    ),
}


def _non_present_model_evaluation(model: SecurityModel, inspection: Inspection) -> Evaluation:
    proxy_unavailable = not model.limitations or list(model.limitations) == [NOT_FASTAPI]
    analyzer = STATIC_ANALYZER if proxy_unavailable else None
    disclaimer = STATIC_DISCLAIMER if proxy_unavailable else None

    base_message = (
        DISABLED_MESSAGE
        if proxy_unavailable
        else "FastAPI security configuration could not be read: " + "; ".join(model.limitations)
    )

    ev = evidence(limitations=list(model.limitations) or None)
    if inspection.state == State.INDETERMINATE:
        ev = StaticSecurityAnalysisRule.add_assessment_limitation(ev)

    static_message, evaluated, findings = _STATIC_ONLY[inspection.state]
    status = "DISABLED" if inspection.state == State.NOT_APPLICABLE else "PARTIAL"
    if static_message is None:
        msg = base_message
    else:
        msg = static_message if proxy_unavailable else f"{base_message} {static_message}"

    return Evaluation(
        status,
        msg,
        evaluated,
        findings,
        ev,
        _Done(()),
        analyzer=analyzer,
        disclaimer=disclaimer,
        coverage=Coverage.of(evaluated, ev["limitations"], (RULE_ID,)),
    )


def _note_unknown(limitations: list[str], found: Unknown) -> None:
    if not found.noted and found.reason not in limitations:
        limitations.append(found.reason)


def _in_scope(rule: SecurityRule, inputs: Inputs) -> bool:
    """Whether the scan evaluates the rule; a rule that needs unreadable source (unknown, never a pass: the limitation
    says why) or does not apply (BootUI leaves such a rule out of every count) is neither evaluated nor skipped."""
    if rule.needs_source and inputs.source is None:
        return False
    try:
        return rule.applies is None or rule.applies(inputs)
    except Exception:  # noqa: BLE001 - unreadable applicability: evaluate, so the check reports its own failure
        return True


def _coverage(inputs: Inputs, settled: Iterable[SecurityRule], static: bool, limitations: Iterable[str]) -> Coverage:
    """The rules whose answer is complete: the model was read in full, and the source too for a rule that reads it.
    Beside a mounted application without readable routes, a middleware rule still concludes for the root application."""
    source_read = inputs.source is not None and not inputs.limitations and not inputs.source.limitations
    settled_ids = [r.definition.id for r in settled if source_read or not r.needs_source]
    concluded: set[tuple[str, str | None]] = set()
    if not inputs.model.limitations and not inputs.facts.limitations:
        concluded.update((rule_id, ALL_SCOPES) for rule_id in settled_ids)
    elif not inputs.facts.limitations and all(map(is_opaque_mount_limitation, inputs.model.limitations)):
        concluded.update((rule_id, None) for rule_id in settled_ids if rule_id in rules_transport.MIDDLEWARE_RULES)
    if static:
        concluded.add((RULE_ID, ALL_SCOPES))
    # the standing WebSocket limitation names what no rule reports on, so it says nothing about a finding
    notes = tuple(item for item in limitations if item != WEBSOCKET_ORIGIN_LIMITATION)
    return Coverage(frozenset(concluded), notes, frozenset({RULE_ID}))


def scan_evaluation(inputs: Inputs) -> Evaluation:
    """Every rule over one scan's inputs (BootUI ``SecurityScanner.scan``): a rule that raises is an analysis error."""
    detector = StaticSecurityAnalysisDetector()
    inspection = detector.inspect(inputs.project_root)
    model = inputs.model
    if not model.present:
        return _non_present_model_evaluation(model, inspection)

    limitations = _limitations(inputs)
    evaluated: list[str] = []
    skipped: list[str] = []
    skip_reasons: dict[str, str] = {}
    findings: list[Finding] = []
    errors: list[RuleDefinition] = []
    settled: list[SecurityRule] = []
    for rule in RULES:
        definition = rule.definition
        if not _in_scope(rule, inputs):
            continue
        try:
            found = rule.check(inputs)
        except Exception:  # noqa: BLE001 - one rule's failure is an analysis error; never a failed scan
            errors.append(definition)
            continue
        if isinstance(found, Unknown):
            skipped.append(definition.id)
            skip_reasons[definition.id] = found.reason
            _note_unknown(limitations, found)
            continue
        evaluated.append(definition.id)
        settled += [] if isinstance(found, PartialViolations) else [rule]
        findings.extend(
            Finding(
                definition.id,
                ADVISOR,
                v.severity or definition.severity,
                v.target,
                v.message,
                identity=v.identity,
                scope=v.scope,
            )
            for v in found
        )

    if inspection.evaluated:
        evaluated.append(RULE_ID)
    if inspection.state == State.NOT_CONFIGURED:
        findings.append(StaticSecurityAnalysisRule.finding())
    elif inspection.state == State.INDETERMINATE:
        limitations.append(LIMITATION_TEXT)

    if errors:
        limitations.append(f"{len(errors)} rule(s) could not be evaluated.")
    status = "PARTIAL" if limitations else "SCANNED"
    chains = tuple(_matcher(c) for c in model.chains)
    report_evidence = evidence(True, not limitations, limitations)
    message = _message(len(chains), limitations)
    return Evaluation(
        status,
        message,
        tuple(evaluated),
        tuple(findings),
        report_evidence,
        _Done(chains, tuple(errors), skip_reasons),
        skipped=tuple(skipped),
        coverage=_coverage(inputs, settled, inspection.evaluated, limitations),
    )


def view_of(settings: SharpitSettings, environ: Mapping[str, str]) -> View:
    """The settings and process state the rules read (active profiles, framework logger levels); nothing is set."""
    production = any(p in settings.disabled_profiles for p in active_profiles(settings, environ))
    loggers = logging.Logger.manager.loggerDict  # read: getLogger() would create a missing logger
    debug = tuple(
        name
        for name in FRAMEWORK_LOGGERS
        if isinstance(logger := loggers.get(name), logging.Logger) and logging.NOTSET < logger.level <= logging.DEBUG
    )
    return View(production, debug)


def build_inputs(
    model: SecurityModel,
    facts: SecurityFacts,
    app: object,
    settings: SharpitSettings,
    environ: Mapping[str, str] = os.environ,
    *,
    endpoints: Sequence[object] | None = None,
) -> Inputs:
    """One scan's inputs: the app source through the one package-root resolver (``engine/appsource.py``)."""
    reasons: list[str] = []
    root = appsource.resolve_app_root(
        app, sys.modules, app_package=settings.app_package, reasons=reasons, endpoints=endpoints
    )
    index = appsource.build_index(root) if root is not None else None  # dropped with the inputs after the scan
    project_root = appsource.find_project_root(root) if root is not None else None
    return Inputs(model, facts, index, view_of(settings, environ), tuple(reasons), project_root=project_root)


SPEC = ScanSpec("security", ANALYZER, DISCLAIMER, NOT_SCANNED_MESSAGE)
RULE_DEFINITIONS = (*[r.definition for r in RULES], StaticSecurityAnalysisRule.rule_definition())


class SecurityService(AdvisorScan):
    """The security advisor on the shared scan core; ``inputs`` is read on each explicit scan only."""

    def __init__(
        self,
        inputs: Callable[[], Inputs],
        dismissals: DismissalStore,
        masker: Masker,
        single_flight: SingleFlight,
        *,
        max_retained: int,
    ) -> None:
        super().__init__(
            SPEC,
            RULE_DEFINITIONS,
            lambda _request: scan_evaluation(inputs()),
            scope=_scope,
            extra_sections=_extra,
            dismissals=dismissals,
            masker=masker,
            single_flight=single_flight,
            max_retained=max_retained,
        )
