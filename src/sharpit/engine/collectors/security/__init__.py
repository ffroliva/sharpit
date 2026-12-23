"""The ``security`` advisor (BootUI ``SecurityScanner``/``SecurityRules``) over the FastAPI security model.

Rules are pure functions of one ``Inputs``: the ``SecurityModel`` (routes, schemes, middleware stacks), the
``SecurityFacts`` (middleware options as facts, never values), the app's ``SourceIndex`` (None when unreadable) and a
``View`` of the settings. A violation names a route, a middleware or a ``file:line``; never a literal or option value.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sharpit.engine.advisors.rules import RuleDefinition, Severity
from sharpit.engine.appsource import ModuleInfo, SourceIndex
from sharpit.engine.spi import SecuredRoute, SecurityFacts, SecurityModel

ADVISOR = "security"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass(frozen=True)
class View:
    """What the rules read from the settings and the process (read on the scan, never changed)."""

    production: bool = False  # an active profile is one of ``disabled_profiles`` (``prod``, ``production``)
    debug_loggers: tuple[str, ...] = ()  # framework loggers whose own level is DEBUG or lower


@dataclass(frozen=True)
class Inputs:
    model: SecurityModel
    facts: SecurityFacts
    source: SourceIndex | None  # None: the app's source could not be resolved (a limitation says why)
    view: View = View()
    limitations: tuple[str, ...] = ()  # source resolution notes
    project_root: Path | None = None


@dataclass(frozen=True)
class Violation:
    target: str  # a route (``POST /items``), a middleware name or ``file:line``
    message: str
    identity: str | None = None  # a stable identity for the fingerprint, when the target is not one
    severity: Severity | None = None  # None: use the rule's declared severity
    scope: str | None = None  # the mount whose middleware it is about; None: the root application


@dataclass(frozen=True)
class Unknown:
    """Outcome of a security rule whose required inputs were unsupported or unreadable (never a pass)."""

    reason: str
    noted: bool = False  # True when the adapter already recorded a limitation for this gap


RuleOutcome = list[Violation] | Unknown


class PartialViolations(list[Violation]):
    """Findings of a rule that could not judge everything: one it does not list may still exist."""


def outcome(found: list[Violation], unknown: bool, reason: str, *, noted: bool = False) -> RuleOutcome:
    """Findings proven from readable input come first; unknown skips only when nothing was found."""
    if found:
        return PartialViolations(found) if unknown else found
    return Unknown(reason, noted=noted) if unknown else []


@dataclass(frozen=True)
class SecurityRule:
    definition: RuleDefinition
    check: Callable[[Inputs], RuleOutcome]
    needs_source: bool = False  # not evaluated when the source is unavailable
    applies: Callable[[Inputs], bool] | None = None  # False: not applicable, neither evaluated nor skipped


def simple(name: str) -> str:
    return name.rpartition(".")[2]


def route_label(route: SecuredRoute) -> str:
    return f"{','.join(route.methods) or 'ANY'} {route.path}"


def chain_has(model: SecurityModel, chain: int, middleware: str) -> bool:
    """The route's middleware stack holds a middleware of that simple class name."""
    if not 0 <= chain < len(model.chains):
        return False
    return any(simple(m) == middleware for m in model.chains[chain].middleware)


def with_unseen(reason: str, middleware: list[str]) -> str:
    """``reason``, naming the middleware that could refuse a request and so keeps the answer unknown."""
    if not middleware:
        return reason
    return f"{reason} sharpit cannot see what the middleware checks: {', '.join(dict.fromkeys(middleware))}."


def rule(
    rule_id: str, name: str, category: str, severity: Severity, description: str, recommendation: str, url: str
) -> RuleDefinition:
    return RuleDefinition(rule_id, name, category, severity, description, recommendation, url)


def source_modules(inputs: Inputs) -> list[ModuleInfo]:
    return list(inputs.source.modules.values()) if inputs.source is not None else []


def located(where: str, line: int, message: str) -> str:
    """``<path> line <N>: <message>``: the path leads, so no ``<path>:`` pair reads as a secret."""
    return f"{where} line {line}: {message}"


def source_violation(where: str, line: int, message: str) -> Violation:
    """A source-located violation whose identity is ``<path>:<line>``, never derived from masked display text."""
    location = f"{where}:{line}"
    return Violation(location, located(where, line, message), identity=location)


_PLAIN_NAME = re.compile(r"[\w.-]+", re.ASCII)


def is_plain(name: str) -> bool:
    """An application-supplied name that holds only word characters, dots and hyphens: safe to show beside a path."""
    return _PLAIN_NAME.fullmatch(name) is not None
