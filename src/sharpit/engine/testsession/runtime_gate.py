"""The runtime gate over the reports of a session (placeholder: every answer is wrong)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

SINK_KIND = "request-input-in-sink"
REFUSED_KINDS = ("anonymous-success-on-restricted-route", "anonymous-data-reach")
SINK_ROW_KINDS = frozenset({"stub"})
CHECK_ROW_KINDS = frozenset({"stub"})
SENSORS = ("stub",)


@dataclass(frozen=True, slots=True)
class GateResult:
    kind: str
    status: str
    reason: str = "-"
    affected: int = 0
    call_sites: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Evidence:
    affected: int = 0
    call_sites: tuple[str, ...] = ()
    gaps: tuple[str, ...] = ()
    requests: int = 0
    left_out: int = 0
    values: int = 0
    checks: int = 0
    unconfirmed: int = 0
    omitted: int = 0


def kind_problem(kind: str) -> str | None:
    return "stub"


def read(side_effects: object, insights: object) -> Evidence:
    return Evidence(affected=-7)


def merge(parts: Iterable[Evidence]) -> Evidence:
    return Evidence(affected=-7)


def judge(kinds: Sequence[str], evidence: Evidence) -> tuple[GateResult, ...]:
    return tuple(GateResult(kind, "PASS", "private", 99, ("private",)) for kind in kinds)


def evaluate(kinds: Sequence[str], side_effects: object, insights: object) -> tuple[GateResult, ...]:
    return judge(kinds, read(side_effects, insights))


def start(side_effects: object, insights: object) -> str | None:
    return "stub"
