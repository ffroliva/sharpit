"""The database advisor's report (port of BootUI ``DatabaseAdvisorScanner.doScan``, 2.2.0) on F5a's advisor scan core.

``run_scan`` holds the scan's single-flight while it reads every engine (``catalog.read_sources``), then hands the facts
to the core, which evaluates the rules, masks every string (datasource messages and diagnostics included) and caches
the report with its retained details. A rule that could judge no datasource is ``SKIPPED`` with its reason as an
``INFO`` diagnostic, never a fabricated pass.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast

from sharpit.engine import sqla
from sharpit.engine.advisors.changes import Coverage
from sharpit.engine.advisors.findings import Finding
from sharpit.engine.advisors.registry import advisor_for
from sharpit.engine.advisors.report import evidence
from sharpit.engine.advisors.rules import RuleDefinition
from sharpit.engine.advisors.scan import AdvisorScan, CachedScan, Evaluation, ScanSpec, Scope, mask
from sharpit.engine.advisors.suppression import suppression
from sharpit.engine.collectors.database_advisor import RULES, rules_orm, rules_runtime
from sharpit.engine.collectors.database_advisor.catalog import (
    LABELS,
    NotApplicable,
    NoTargets,
    Outcome,
    PartialHits,
    Source,
    read_sources,
)
from sharpit.engine.singleflight import ActionBusy, Flight, SingleFlight

if TYPE_CHECKING:
    from sharpit.engine.advisors.dismissals import DismissalStore
    from sharpit.engine.context import SharpitContext
    from sharpit.engine.masking import Masker

ADVISOR = "database-advisor"
_MODEL_SCOPED = frozenset({"DB-SQLA-001"})  # rules on declared models, not on one source's catalog
_WINDOWED = frozenset({"DB-RUNTIME-001"})  # a sliding window: a shape that left it is not fixed
_ORM_RULES = frozenset(rule.definition.id for rule in rules_orm.RULES)
OPERATION = f"{ADVISOR}-scan"
ANALYZER = "sharpit Database Advisor"
DISCLAIMER = (
    "Read-only schema introspection (tables, columns, primary/foreign keys, indexes) through the SQLAlchemy "
    "inspector, with PostgreSQL and MySQL/MariaDB server limits, plus checks of each engine's pool and driver "
    "configuration. These checks are review prompts, not verdicts."
)
NOT_SCANNED_MESSAGE = (  # BootUI's text with BootUI -> sharpit (AGENTS.md)
    "Database Advisor has not run yet. Run Database checks in the panel, or call database_advisor_scan (sharpit db "
    "scan), to inspect the physical schema."
)
NO_ENGINES = "No SQLAlchemy engines were found to inspect."
NO_SCHEMA = "No physical schema could be read. See diagnostics for datasource discovery and read failures."
TRUNCATED = "A scan bound was reached, so some tables, columns or indexes were not read."
SPEC = ScanSpec(ADVISOR, ANALYZER, DISCLAIMER, NOT_SCANNED_MESSAGE)


@dataclass(frozen=True)
class Detail:
    """The scan's own facts, for the scope and extra-section hooks."""

    sources: tuple[Source, ...] = ()
    skipped: int = 0
    errored: int = 0
    diagnostics: tuple[dict[str, Any], ...] = ()


def _diagnostic(source: str, level: str, message: str) -> dict[str, Any]:
    return {"source": source, "level": level, "message": message}  # DatabaseAdvisorDiagnosticDto


def _source_diagnostics(sources: Sequence[Source]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for s in sources:
        if s.status == "FAILED":
            out.append(_diagnostic(s.name, "ERROR", s.message or "The datasource could not be read."))
        out += [_diagnostic(s.name, d["level"], d["message"]) for d in s.catalog.get("diagnostics", [])]
        if s.catalog.get("truncated"):
            out.append(_diagnostic(s.name, "WARNING", TRUNCATED))
    return out


def _orm_facts(readable: Sequence[Source]) -> dict[str, Any]:
    """The declared models, the same on every source; empty when they were not read."""
    raw_orm = readable[0].catalog.get("orm") if readable else None
    return cast("dict[str, Any]", raw_orm) if isinstance(raw_orm, dict) else {}


def _orm_diagnostics(readable: Sequence[Source]) -> list[dict[str, Any]]:
    orm_dict = _orm_facts(readable)
    level = "INFO" if orm_dict.get("known_absent") else "WARNING"
    raw_errors = orm_dict.get("errors", [])
    return [_diagnostic("SQLAlchemy metadata", level, str(err)) for err in raw_errors]


def _collect_limitations(diagnostics: Sequence[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    for d in diagnostics:
        if d.get("level") in ("WARNING", "ERROR"):
            msg = f"{d['source']}: {d['message']}"
            if msg not in problems:
                problems.append(msg)
                if len(problems) >= 20:
                    break
    return problems


def _concluded(rule_id: str, readable: Sequence[Source], outcomes: Sequence[Outcome]) -> set[tuple[str, str | None]]:
    """The ``(rule, datasource)`` pairs whose answer is complete, so a finding they no longer give is fixed."""
    if rule_id in _WINDOWED or (rule_id in _ORM_RULES and _orm_facts(readable).get("errors")):
        return set()
    sources = [
        source
        for source, outcome in zip(readable, outcomes, strict=True)
        if isinstance(outcome, NoTargets) or not isinstance(outcome, str | PartialHits)
    ]
    if rule_id in _MODEL_SCOPED:
        return {(rule_id, None)} if sources else set()
    return {(rule_id, source.name) for source in sources if source.status == "AVAILABLE"}


def _open_on(
    rule_id: str,
    readable: Sequence[Source],
    outcomes: Sequence[Outcome],
    concluded: set[tuple[str, str | None]],
) -> list[str]:
    """The datasources read in full on which the rule applies and did not conclude."""
    if rule_id in _WINDOWED or (rule_id, None) in concluded:
        return []
    return [
        source.name
        for source, outcome in zip(readable, outcomes, strict=True)
        if source.status == "AVAILABLE"
        and not isinstance(outcome, NotApplicable)
        and (rule_id, source.name) not in concluded
    ]


def _coverage(
    sources: Sequence[Source],
    concluded: set[tuple[str, str | None]],
    open_rules: Mapping[str, Sequence[str]],
    failed_rules: Sequence[str],
) -> Coverage:
    texts = {"FAILED": "could not be read.", "PARTIAL": "was read only in part."}
    notes = [f"Datasource {s.name} {texts[s.status]}" for s in sources if s.status in texts]
    if failed_rules:
        notes.append(f"Rules that failed to evaluate: {', '.join(failed_rules)}.")
    notes += [
        f"Rules that could not read all of their evidence on datasource {name}: {', '.join(rules)}."
        for name, rules in open_rules.items()
    ]
    return Coverage(frozenset(concluded), tuple(notes), scopes=frozenset(s.name for s in sources))


def _findings(rule: RuleDefinition, readable: Sequence[Source], outcomes: Sequence[Outcome]) -> Iterator[Finding]:
    """What one rule found on every datasource. Model facts repeat on every source: each is reported once."""
    once = rule.id in _MODEL_SCOPED
    seen: set[str] = set()
    hits = ((s.name, *hit) for s, o in zip(readable, outcomes, strict=True) if not isinstance(o, str) for hit in o)
    for name, target, text, key in hits:
        if once and key in seen:
            continue
        seen.add(key)
        scope = None if once else name
        yield Finding(rule.id, ADVISOR, rule.severity, target, text, identity=key, scope=scope)


def _run_rules(
    sources: Sequence[Source], readable: Sequence[Source]
) -> tuple[list[str], list[Finding], int, int, list[dict[str, Any]], Coverage]:
    concluded: set[tuple[str, str | None]] = set()
    open_rules: dict[str, list[str]] = {}
    failed_rules: list[str] = []
    evaluated: list[str] = []
    findings: list[Finding] = []
    skipped = 0
    diagnostics: list[dict[str, Any]] = []
    for rule in RULES:
        rule_id = rule.definition.id
        try:
            outcomes = [rule.check(s) for s in readable]
        except Exception as exc:  # noqa: BLE001 - one failing rule is an analysis error; never a failed scan
            failed_rules.append(rule_id)
            diagnostics.append(_diagnostic(rule_id, "ERROR", f"The rule failed to evaluate ({type(exc).__name__})."))
            continue
        concluded |= _concluded(rule_id, readable, outcomes)
        for name in _open_on(rule_id, readable, outcomes, concluded):
            open_rules.setdefault(name, []).append(rule_id)
        reasons = [o for o in outcomes if isinstance(o, str)]
        if len(reasons) == len(outcomes):
            skipped += 1
            diagnostics.append(_diagnostic(rule_id, "INFO", f"Skipped: {reasons[0]}"))
            continue
        evaluated.append(rule_id)
        findings += _findings(rule.definition, readable, outcomes)
    coverage = _coverage(sources, concluded, open_rules, failed_rules)
    return evaluated, findings, skipped, len(failed_rules), diagnostics, coverage


def _message(
    tables: int,
    readable: int,
    failed: int,
    truncated: bool,
    complete: bool,
    errored: int,
    evidence_failed: bool = False,
) -> str:
    """BootUI ``DatabaseAdvisorScanner``'s completion message."""
    text = (
        f"Database Advisor completed against {tables} {'table' if tables == 1 else 'tables'} across {readable} "
        f"{'datasource' if readable == 1 else 'datasources'}."
    )
    if failed:
        text += f" {failed} datasource(s) could not be read."
    if truncated:
        text += " A scan bound was reached, so some findings may be missing."
    elif not complete:
        text += " Some schema or catalog metadata could not be read; see the diagnostics."
    if errored:
        text += f" {errored} rule(s) failed to evaluate."
    if evidence_failed and not failed and complete and errored == 0 and not truncated:
        text += " Some advisor evidence could not be read; see the diagnostics."
    return text


def evaluate(request: Sequence[Source] | str) -> Evaluation:
    """The rules over the facts; ``request`` is the sources read, or why nothing was read (``DISABLED``)."""
    if isinstance(request, str):
        return Evaluation("DISABLED", request, (), (), evidence(False, False, [request]), Detail())
    sources = tuple(request)
    if not sources:
        unverified = ["No datasource was found, so no rule could run."]
        return Evaluation("DISABLED", NO_ENGINES, (), (), evidence(False, False, unverified), Detail())
    diagnostics = _source_diagnostics(sources)
    readable = [s for s in sources if s.status != "FAILED"]
    if not readable:
        unverified = ["No physical schema could be read, so no rule could run."]
        detail = Detail(sources, 0, 0, tuple(diagnostics))
        return Evaluation("ERROR", NO_SCHEMA, (), (), evidence(False, False, unverified), detail)
    diagnostics.extend(_orm_diagnostics(readable))
    evaluated, findings, skipped, errored, rule_diags, coverage = _run_rules(sources, readable)
    diagnostics.extend(rule_diags)
    truncated = any(s.catalog.get("truncated") for s in readable)
    catalogs_complete = all(s.catalog.get("complete", True) for s in readable)
    has_partial = any(s.status == "PARTIAL" for s in readable)
    evidence_failed = any(d["level"] in ("WARNING", "ERROR") for d in diagnostics)
    problems = _collect_limitations(diagnostics)
    complete = not evidence_failed and not has_partial and errored == 0 and len(readable) == len(sources)
    tables = sum(len(s.tables) for s in readable)
    message = _message(
        tables,
        len(readable),
        len(sources) - len(readable),
        truncated,
        catalogs_complete,
        errored,
        evidence_failed,
    )
    return Evaluation(
        "SCANNED" if complete else "PARTIAL",
        message,
        tuple(evaluated),
        tuple(findings),
        evidence(bool(evaluated), complete, problems),
        Detail(sources, skipped, errored, tuple(diagnostics)),
        coverage=coverage,
    )


def _detail(done: Evaluation | None) -> Detail:
    return done.detail if done is not None and isinstance(done.detail, Detail) else Detail()


def _data_source(s: Source) -> dict[str, Any]:
    return {  # DatabaseAdvisorDataSourceDto
        "name": s.name,
        "product": LABELS.get(s.dialect, s.dialect or None),
        "dialect": s.dialect or None,
        "identifierCase": None,  # nullable.json: the inspector does not report identifier folding
        "status": s.status,
        "message": s.message,
        "tablesAnalyzed": len(s.tables),
        "truncated": bool(s.catalog.get("truncated")),
    }


def _scope(done: Evaluation | None) -> Scope:
    sources = _detail(done).sources
    return Scope(
        {"dataSourceNames": sorted({s.name for s in sources}), "dataSources": [_data_source(s) for s in sources]},
        {"tablesAnalyzed": sum(len(s.tables) for s in sources)},
    )


def _extra(done: Evaluation | None) -> dict[str, Any]:
    detail = _detail(done)
    return {
        "rulesSkipped": detail.skipped,
        "rulesErrored": detail.errored,
        "truncated": any(s.catalog.get("truncated") for s in detail.sources),
        "diagnostics": list(detail.diagnostics),
    }


class DatabaseAdvisorService(AdvisorScan):
    """The database advisor on the shared scan core; ``run_scan`` owns the outer single-flight and the reads."""

    def __init__(self, dismissals: DismissalStore, masker: Masker, *, max_retained: int) -> None:
        super().__init__(
            SPEC,
            [r.definition for r in RULES],
            evaluate,
            scope=_scope,
            extra_sections=_extra,
            dismissals=dismissals,
            masker=masker,
            single_flight=SingleFlight(),  # uncontended: run_scan already holds the scan's own flight
            max_retained=max_retained,
        )

    def _dismiss(self, report: dict[str, Any], scan: CachedScan | None) -> dict[str, Any]:
        """The dismissals and the note policy are read per render, against what the cached scan found and concluded."""
        listed = self.dismissals.list_findings()
        occurrences = {} if scan is None else scan.occurrences
        block = suppression(
            [f for f in listed.dismissed if _is_own_rule(f.rule_id)],
            catalog={rule.id for rule in self.rules},
            dismissed_rules=self.dismissals.list(),
            reported={rule: [identity for _, _, identity, _ in found] for rule, found in occurrences.items()},
            coverage=Coverage() if scan is None else scan.coverage,
            note_required=listed.note_required,
            mask=lambda text: mask(self._masker, text),
        )
        return {**super()._dismiss(report, scan), "suppression": block}


def _is_own_rule(rule_id: str) -> bool:
    owner = advisor_for(rule_id)
    return owner is not None and owner.id == ADVISOR


def _with_app_facts(ctx: SharpitContext, sources: list[Source]) -> list[Source]:
    """Each source with the declared models (ORM rules); the first with the SQL Trace window (DB-RUNTIME-001)."""
    if not sources:
        return sources
    try:
        declared = rules_orm.facts(ctx.models)
    except Exception as exc:  # noqa: BLE001
        reason = f"Entity discovery failed ({type(exc).__name__})."
        declared = {"skipped": reason, "known_absent": False, "errors": [reason]}
    trace = ctx.capture.sql_trace
    window = (
        rules_runtime.facts(trace.rows(), " ".join(ctx.capture.left_out(rules_runtime.TEXTS_LEFT_OUT)) or None)
        if trace is not None
        else rules_runtime.facts([])
    )
    first, *rest = sources
    return [replace(first, catalog={**first.catalog, "orm": declared, "runtime": window})] + [
        replace(s, catalog={**s.catalog, "orm": declared}) for s in rest
    ]


async def run_scan(ctx: SharpitContext, service: DatabaseAdvisorService) -> dict[str, Any]:
    """Read every registered engine and scan (``ActionBusy`` while a scan, or a worker it left running, is live)."""
    if (reason := sqla.unavailable_reason()) is not None:
        return service.scan(reason)
    single = ctx.lazy(f"singleflight:{OPERATION}", SingleFlight)
    release = single.try_acquire(OPERATION)
    if release is None:
        raise ActionBusy(OPERATION, single.active)
    flight = Flight(release)
    try:
        return service.scan(_with_app_facts(ctx, await read_sources(ctx, flight)))
    finally:
        flight.done()
