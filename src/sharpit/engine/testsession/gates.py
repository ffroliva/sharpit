"""The count gates (0.3.0 spec §6.4): queries, N+1 and swallowed exceptions in the call phase. Counts, never time."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from sharpit.engine.advisors.dismissals import is_dismissable_identity
from sharpit.engine.advisors.findings import Finding
from sharpit.engine.advisors.findings import fails as fails  # the one predicate, re-exported
from sharpit.engine.advisors.rules import Severity

if TYPE_CHECKING:
    from sharpit.engine.testsession.facts import PhaseFacts, SwallowedFact, TestFacts

ADVISOR = "test-runtime"
MAX_QUERIES = "sharpit.max-queries"
N_PLUS_ONE = "sharpit.n-plus-one"
EXCEPTION = "sharpit.exception"
SWALLOWED = "sharpit.swallowed-exception"
UNBOUNDED_READ = "sharpit.unbounded-read"
SECRET_OUTPUT = "sharpit.secret-output"  # noqa: S105
GATE_IDS = (MAX_QUERIES, N_PLUS_ONE, EXCEPTION, SWALLOWED, UNBOUNDED_READ, SECRET_OUTPUT)
# said by a swallowed-exception finding whose exception a test double raised (issue 68); the severity is unchanged
TEST_DOUBLE_NOTE = "a test double raised this, so this code path did not run"
# a relationship site that starts with this names the declaration, not the load: no application frame was on the stack
LAZY_LOAD_OUTSIDE_APP = "outside application code"
# PEP 249 error classes (sqlite3, the DB-API drivers and SQLAlchemy keep these names): a failed query swallowed into a
# default value hides a broken schema or statement (bench D13). shortcut: matched by class name only, so a driver
# subclass with its own name (psycopg's UndefinedTable, unwrapped) stays a note; upgrade: record the MRO in the fact.
DATABASE_ERRORS = frozenset(
    {
        "DatabaseError",
        "DBAPIError",
        "OperationalError",
        "ProgrammingError",
        "IntegrityError",
        "DataError",
        "InternalError",
        "InterfaceError",
        "NotSupportedError",
    }
)


@dataclass(frozen=True)
class Budget:
    max_queries: int | None
    allow_n_plus_one: bool
    max_exceptions: int
    allow_swallowed: bool = False
    allow_unbounded_read: bool = False
    unbounded_read_factor: int = 2
    reason: str | None = None


def _finding(
    rule_id: str,
    target: str,
    message: str,
    node_id: str,
    dismissed: Collection[str],
    identity: str | None = None,
    dismissed_pairs: Collection[tuple[str, str]] = (),
    observed: int | None = None,
    *,
    severity: Severity = "HIGH",
    reason: str | None = None,
) -> Finding:
    fingerprint = Finding(rule_id, ADVISOR, severity, target, message, node_id, identity=identity).fingerprint
    is_dismissed = fingerprint in dismissed or (rule_id, identity or target) in dismissed_pairs
    return Finding(
        rule_id, ADVISOR, severity, target, message, node_id, is_dismissed, identity, observed, reason=reason
    )


def _legacy_identities(fact: SwallowedFact) -> list[str]:
    """The line-keyed identities of 0.4.0 to 0.6.0, ``<path>:<line>:<Type>``, which no entry can use any more: with the
    path relative to the rootdir and, as the old versions wrote it, relative to the working directory."""
    locations = dict.fromkeys(location for location in (fact.location, fact.legacy_location) if location)
    return [f"{location}:{fact.type_name}" for location in locations]


def _fingerprint(identity: str, node: str) -> str:
    return Finding(SWALLOWED, ADVISOR, "HIGH", "", "", node, identity=identity).fingerprint


_UNSTORABLE = "cannot be stored as a dismissedFindings key"
_FINGERPRINT_ROUTE = "dismiss its fingerprint {} in dismissedRules (that covers this test only)"


def _swallowed_findings(
    call: PhaseFacts,
    budget: Budget,
    node: str,
    dismissed: Collection[str],
    dismissed_pairs: Collection[tuple[str, str]],
) -> list[Finding]:
    """A programming or database error swallowed by a broad handler fails the test unless relaxed; any other swallow is
    a note. A fact from a worker of the earlier form has only the line-keyed identity, which is then its key."""
    found: list[Finding] = []
    for fact in call.swallowed:
        gating = fact.programming_error or fact.type_name in DATABASE_ERRORS
        severity: Severity = "HIGH" if gating and not budget.allow_swallowed else "INFO"
        reason = budget.reason if budget.allow_swallowed else None
        identity = fact.identity or _legacy_identities(fact)[0]
        if is_dismissable_identity(identity):
            tail = f"identity {identity}"
        else:
            tail = f"its identity {_UNSTORABLE}; {_FINGERPRINT_ROUTE.format(_fingerprint(identity, node))}"
        double = f"{TEST_DOUBLE_NOTE}; " if fact.test_double else ""
        message = (
            f"{fact.type_name} swallowed by a broad except clause at {fact.location} (neither re-raised nor logged); "
            f"{double}{tail}"
        )
        found.append(
            _finding(
                SWALLOWED,
                fact.location,
                message,
                node,
                dismissed,
                identity,
                dismissed_pairs,
                1,
                severity=severity,
                reason=reason,
            )
        )
    return found


def legacy_dismissal_warnings(facts: TestFacts, dismissed_pairs: Collection[tuple[str, str]]) -> list[str]:
    """A warning for every line-keyed ``dismissedFindings`` entry that matches a swallowed exception of this test: it
    dismisses nothing now, and the warning names the key of the clause on that line, to replace it with."""
    call = facts.phases.get("call")
    warnings: list[str] = []
    for fact in () if call is None else call.swallowed:
        if fact.identity is None:
            continue
        for legacy in _legacy_identities(fact):
            if (SWALLOWED, legacy) not in dismissed_pairs:
                continue
            lead = (
                f"dismissedFindings entry '{SWALLOWED} {legacy}' is keyed by a line number and no longer dismisses "
                "anything; "
            )
            if (SWALLOWED, fact.identity) in dismissed_pairs:
                tail = f"'{SWALLOWED} {fact.identity}' already dismisses that clause: remove the line-keyed entry"
            elif not is_dismissable_identity(fact.identity):
                route = _FINGERPRINT_ROUTE.format(_fingerprint(fact.identity, facts.key.node_id))
                tail = f"the clause on that line has an identity that {_UNSTORABLE}: {route}"
            else:
                tail = (
                    f"the clause on that line has the key '{SWALLOWED} {fact.identity}': replace the entry with that "
                    "key if that is the clause you meant"
                )
            warnings.append(lead + tail)
    return warnings


def _unbounded_read_findings(
    call: PhaseFacts,
    budget: Budget,
    node: str,
    dismissed: Collection[str],
    dismissed_pairs: Collection[tuple[str, str]],
) -> list[Finding]:
    if budget.allow_unbounded_read:
        return []
    found: list[Finding] = []
    for fact in call.unbounded_reads:
        if fact.has_limit or fact.loaded < fact.page_size * budget.unbounded_read_factor:
            continue
        location = f" at {fact.location}" if fact.location else ""
        message = (
            f"{fact.template or fact.route} materialized {fact.loaded} {fact.entity} rows for page size "
            f"{fact.page_size}{location}; "
            f"masked statement: {fact.statement}"
        )
        found.append(
            _finding(
                UNBOUNDED_READ,
                fact.statement,
                message,
                node,
                dismissed,
                identity=f"{fact.route}:{fact.statement}",
                dismissed_pairs=dismissed_pairs,
                observed=fact.loaded,
            )
        )
    return found


def _n_plus_one_message(call: PhaseFacts, group: str, count: int) -> str:
    message = f"{count} executions of one SELECT in the call phase"
    relation = call.relationship_of.get(group)
    if relation is None:
        site = call.statement_sites.get(group)
        if site is None:
            return message
        location, batched = site
        statement = call.sql_of.get(group, "the masked SELECT")
        return (
            f"{message}; first at {location or 'unknown'}; batch into one query: {batched}; "
            f"masked statement: {statement}"
        )
    identity, collection = relation
    relation_count = call.relationship_loads.get(identity, count)
    loader = "selectinload" if collection else "joinedload"
    statement = call.sql_of.get(group, call.sql_of.get(identity, "the masked SELECT"))
    site = call.relationship_sites.get(identity) or "unknown"
    where = site if site.startswith(LAZY_LOAD_OUTSIDE_APP) else f"at {site}"
    return (
        f"{identity} lazy-loaded {relation_count} times; {loader}({identity}); "
        f"first lazy load {where}; "
        f"masked statement: {statement}; {message}"
    )


def _query_findings(
    call: PhaseFacts,
    node: str,
    budget: Budget,
    dismissed: Collection[str],
    dismissed_pairs: Collection[tuple[str, str]],
) -> list[Finding]:
    if budget.max_queries is None or call.queries <= budget.max_queries:
        return []
    message = f"{call.queries} queries in the call phase (budget {budget.max_queries})"
    return [
        _finding(
            MAX_QUERIES,
            node,
            message,
            node,
            dismissed,
            dismissed_pairs=dismissed_pairs,
            observed=call.queries,
        )
    ]


def _n_plus_one_findings(
    call: PhaseFacts,
    node: str,
    budget: Budget,
    threshold: int,
    dismissed: Collection[str],
    dismissed_pairs: Collection[tuple[str, str]],
) -> list[Finding]:
    if budget.allow_n_plus_one:
        return []
    found: list[Finding] = []
    for group, count in call.selects.items():
        if count >= max(2, threshold):
            found.append(
                _finding(
                    N_PLUS_ONE,
                    call.sql_of.get(group, group),
                    _n_plus_one_message(call, group, count),
                    node,
                    dismissed,
                    group,
                    dismissed_pairs,
                    count,
                )
            )
    return found


def _exception_findings(
    call: PhaseFacts,
    node: str,
    budget: Budget,
    dismissed: Collection[str],
    dismissed_pairs: Collection[tuple[str, str]],
) -> list[Finding]:
    if call.exceptions <= budget.max_exceptions:
        return []
    return [
        _finding(
            EXCEPTION,
            f"{node}#{group}",
            f"{type_name}: {text} (swallowed)",
            node,
            dismissed,
            dismissed_pairs=dismissed_pairs,
            observed=1,
        )
        for group, (type_name, text) in call.exception_groups.items()
    ]


def _annotate_baseline(found: list[Finding], baseline: Mapping[str, int | None]) -> list[Finding]:
    annotated: list[Finding] = []
    for finding in found:
        old_count = baseline.get(finding.fingerprint)
        existing = finding.fingerprint in baseline and (
            old_count is None or finding.observed is None or finding.observed <= old_count
        )
        annotated.append(replace(finding, baseline_state="existing" if existing else "new"))
    return annotated


_DECLARED_PREFIX = "the declared secret '"


def secret_label(message: str) -> str | None:
    """The label named by a ``sharpit.secret-output`` message, or None if the text is not of that shape."""
    if not message.startswith(_DECLARED_PREFIX):
        return None
    label, sep, _ = message.removeprefix(_DECLARED_PREFIX).partition("' ")
    return label if sep and label else None


def _secret_output_findings(
    call: PhaseFacts, node: str, dismissed: Collection[str], dismissed_pairs: Collection[tuple[str, str]]
) -> list[Finding]:
    return [
        _finding(
            SECRET_OUTPUT,
            sink,
            f"{_DECLARED_PREFIX}{label}' reached the test's {sink} output; mask it where it is written",
            node,
            dismissed,
            f"{label}:{sink}",
            dismissed_pairs,
        )
        for label, sink in call.secret_outputs
    ]


def evaluate_test(
    facts: TestFacts,
    budget: Budget,
    n_plus_one_threshold: int,
    dismissed: Collection[str],
    dismissed_pairs: Collection[tuple[str, str]] = (),
    baseline: Mapping[str, int | None] | None = None,
) -> list[Finding]:
    """The gate findings of one test attempt (call phase only); a dismissed fingerprint stays listed, not failing."""
    call = facts.phases.get("call")
    if call is None:
        return []
    node = facts.key.node_id
    found = _query_findings(call, node, budget, dismissed, dismissed_pairs)
    found.extend(_n_plus_one_findings(call, node, budget, n_plus_one_threshold, dismissed, dismissed_pairs))
    found.extend(_exception_findings(call, node, budget, dismissed, dismissed_pairs))
    found.extend(_swallowed_findings(call, budget, node, dismissed, dismissed_pairs))
    found.extend(_unbounded_read_findings(call, budget, node, dismissed, dismissed_pairs))
    found.extend(_secret_output_findings(call, node, dismissed, dismissed_pairs))
    return found if baseline is None else _annotate_baseline(found, baseline)


_UNRELAXED = Budget(0, False, 0)


def unrelaxed_findings(facts: TestFacts) -> list[Finding]:
    """What every phase of one attempt shows under an unrelaxed budget, so no budget or marker hides a finding.

    Every phase counts for every rule, although the gates evaluate only the call phase. Max-queries counts the queries
    of all phases summed, so queries moved into or split across fixtures are not proof of a fix.
    """
    from sharpit.engine.testsession.facts import PhaseFacts

    shown: list[Finding] = []
    for phase in facts.phases.values():
        shown.extend(evaluate_test(replace(facts, phases={"call": phase}), _UNRELAXED, 2, ()))
    summed = PhaseFacts(queries=sum(phase.queries for phase in facts.phases.values()))
    whole = evaluate_test(replace(facts, phases={"call": summed}), _UNRELAXED, 2, ())
    return [f for f in shown if f.rule_id != MAX_QUERIES] + [f for f in whole if f.rule_id == MAX_QUERIES]
