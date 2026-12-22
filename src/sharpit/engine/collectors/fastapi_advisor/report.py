"""``FastapiReport`` texts, the rule catalogue and the advisor on the shared scan core (BootUI ``SpringScanner``).

The shape (``inspected``/``componentsAnalyzed`` scope keys, ``analysisErrors``) is built by ``engine/advisors/scan.py``.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, cast

from sharpit.engine import appsource
from sharpit.engine.advisors.changes import Coverage
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.advisors.findings import Finding
from sharpit.engine.advisors.report import evidence
from sharpit.engine.advisors.rules import RuleDefinition
from sharpit.engine.advisors.scan import AdvisorScan, Evaluation, ScanSpec, Scope
from sharpit.engine.appsource import SourceIndex
from sharpit.engine.collectors.fastapi_advisor import rules_app, rules_async, rules_models
from sharpit.engine.collectors.fastapi_advisor.handlers import Endpoint, Handler, Hit, index_handlers, route_endpoints
from sharpit.engine.masking import Masker
from sharpit.engine.singleflight import SingleFlight
from sharpit.engine.spi import AppInfo
from sharpit.settings import SharpitSettings

ADVISOR = "fastapi"
ANALYZER = "sharpit FastAPI Advisor"
DISCLAIMER = (
    "Bounded FastAPI route and source checks are review prompts, not runtime or deployment verdicts. Unknown "
    "observations are unevaluated; validate advice against the application's requirements."
)
NOT_SCANNED_MESSAGE = (
    "FastAPI Advisor has not run yet. Run FastAPI checks in the panel, or call fastapi_scan (sharpit fastapi scan), "
    "to inspect the application."
)

RULES: tuple[RuleDefinition, ...] = (*rules_async.RULES, *rules_models.RULES, *rules_app.RULES)

SPEC = ScanSpec(ADVISOR, ANALYZER, DISCLAIMER, NOT_SCANNED_MESSAGE)
_BY_ID = {rule.id: rule for rule in RULES}
_APP_RULES = frozenset({rules_app.DEBUG.id, rules_app.DEFAULT_TITLE.id})  # read from the app object, not the source
_INDEX_RULES = frozenset({rules_async.HTTP_TIMEOUT.id, rules_models.PYDANTIC_V1.id, rules_app.ON_EVENT.id})


def _source_checks(handlers: Sequence[Handler], index: SourceIndex) -> dict[str, list[Hit]]:
    return {
        rules_async.SYNC_IO.id: rules_async.sync_io(handlers),
        rules_async.ASYNC_BLOCKING.id: rules_async.async_blocking(handlers),
        rules_async.HTTP_TIMEOUT.id: rules_async.http_timeout(index),
        rules_async.HEAVY_BACKGROUND.id: rules_async.heavy_background(handlers),
        rules_models.PYDANTIC_V1.id: rules_models.pydantic_v1(index),
        rules_models.DICT_RESPONSE.id: rules_models.dict_response(handlers),
        rules_app.ON_EVENT.id: rules_app.on_event(index),
        rules_app.BROAD_EXCEPT.id: rules_app.broad_except(handlers),
    }


def _coverage(evaluated: Iterable[str], notes: Sequence[str], skipped: Sequence[str]) -> Coverage:
    """A rule over the whole source needs all of it; a rule over the handlers needs every handler too."""
    every_handler = not notes
    every_module = len(notes) == len(skipped)  # the notes hold the skipped handlers and what of the source is unread
    concluded = [
        rule_id
        for rule_id in evaluated
        if every_handler or rule_id in _APP_RULES or (every_module and rule_id in _INDEX_RULES)
    ]
    return Coverage.of(concluded, notes, _APP_RULES)


def evaluate(
    app: object, endpoints: Sequence[Endpoint], index: SourceIndex | None, limitations: Sequence[str] = ()
) -> Evaluation:
    """One pass of the rules: the app object's own attributes always, source rules when the app's source is indexed."""
    notes = list(limitations)
    hits: dict[str, list[Hit]] = {
        rules_app.DEBUG.id: rules_app.debug(app),
        rules_app.DEFAULT_TITLE.id: rules_app.default_title(app),
    }
    handlers: list[Handler] = []
    skipped: list[str] = []
    if index is not None:
        handlers, skipped = index_handlers(endpoints, index)
        notes += [*index.limitations, *skipped]
        hits.update(_source_checks(handlers, index))
    findings = tuple(
        Finding(rule_id, ADVISOR, _BY_ID[rule_id].severity, target, message)
        for rule_id, found in hits.items()
        for target, message in found
    )
    unevaluated = len(RULES) - len(hits)
    inspected = [
        f"Routes: {len(endpoints)}; handlers analysed: {len(handlers)}; source parsed, never executed.",
        "Configuration is not proof of execution, authorization, or network reachability.",
        f"Unevaluated rules (inapplicable or required evidence unavailable): {unevaluated}.",
        *notes,
    ]
    message = (
        f"FastAPI Advisor completed against {len(handlers)} route handler(s); see unevaluated observations and "
        "analysis errors."
    )
    detail = {"inspected": inspected, "components": len(handlers)}
    status = "SCANNED" if index is not None else "PARTIAL"  # without the source, the source rules never ran
    return Evaluation(
        status,
        message,
        tuple(hits),
        findings,
        evidence(True, not notes, notes),
        detail,
        coverage=_coverage(hits, notes, skipped),
    )


def _scope(done: Evaluation | None) -> Scope:
    raw: object = done.detail if done is not None else None
    detail: Mapping[str, Any] = cast("Mapping[str, Any]", raw) if isinstance(raw, Mapping) else {}
    return Scope({"inspected": list(detail.get("inspected", []))}, {"componentsAnalyzed": detail.get("components", 0)})


def _extra(_done: Evaluation | None) -> Mapping[str, Any]:
    return {"analysisErrors": []}  # no rule reports ERROR: a rule that cannot see its evidence is skipped


def _non_fastapi_evaluation(framework: str) -> Evaluation:
    detail = f" (detected {framework})" if framework and framework != "Unknown" else ""
    limitation = f"The application is not a FastAPI app{detail}; FastAPI Advisor rules were not evaluated."
    inspected = [
        "Routes: 0; handlers analysed: 0; source parsed, never executed.",
        f"Unevaluated rules (inapplicable or required evidence unavailable): {len(RULES)}.",
        limitation,
    ]
    return Evaluation(
        "DISABLED",
        f"No FastAPI application was found to inspect{detail}.",
        (),
        (),
        evidence(False, False, [limitation]),
        {"inspected": inspected, "components": 0},
    )


def scan_app(
    introspector: object,
    settings: SharpitSettings,
    *,
    endpoints: Sequence[Endpoint] | None = None,
) -> Evaluation:
    """POST/CLI only: the app object from the introspector, its root from the one resolver, its source indexed."""
    info_reader = getattr(introspector, "app_info", None)
    info = info_reader() if callable(info_reader) else None
    serves = getattr(introspector, "serves_fastapi", None)  # a mounted FastAPI app is still scanned
    if isinstance(info, AppInfo) and info.framework != "FastAPI" and not (callable(serves) and serves()):
        return _non_fastapi_evaluation(info.framework)
    app = getattr(introspector, "app", None)
    resolved_endpoints = route_endpoints(introspector) if endpoints is None else list(endpoints)
    reasons: list[str] = []
    root = appsource.resolve_package_root(
        app,
        sys.modules,
        app_package=settings.app_package,
        reasons=reasons,
        endpoints=[e.target for e in resolved_endpoints] if endpoints is not None or resolved_endpoints else None,
    )
    index = None
    if root is not None:
        index = appsource.build_index(
            root, max_files=settings.architecture_max_files, max_file_bytes=settings.architecture_max_file_bytes
        )
    return evaluate(app, resolved_endpoints, index, reasons)


class FastapiAdvisor(AdvisorScan):
    """The FastAPI advisor on the shared scan core; ``run`` evaluates the rules for one scan."""

    def __init__(
        self,
        run: Callable[[Any], Evaluation],
        dismissals: DismissalStore,
        masker: Masker,
        single_flight: SingleFlight,
        *,
        max_retained: int,
    ) -> None:
        super().__init__(
            SPEC,
            RULES,
            run,
            scope=_scope,
            extra_sections=_extra,
            dismissals=dismissals,
            masker=masker,
            single_flight=single_flight,
            max_retained=max_retained,
        )
