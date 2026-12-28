"""The runtime gate: did request input reach a sink during the session (BootUI 2.8.0, ``CiRuntimeGate``).

``read`` turns the answers of ``get_side_effects`` (query ``security-sinks``) and ``get_runtime_insights`` of one
application into ``Evidence``, ``merge`` adds the evidence of several applications or processes, and ``judge`` judges
the sum once. A proven observation is a violation. Anything short of positive evidence that the checks ran completely
and found nothing leaves the kind not assessed, never passed. Nothing here raises on a report it cannot read.

What a pass does not show: ``requestValueChecks`` counts every text compared with a request's values, also one the
framework hands over (FastAPI opens the source file of a handler on its first request), so it does not prove that the
application's own code reached a sink. SQL text is compared only where SQL Trace captures it, and the reports have no
field that says whether it does.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

type Status = Literal["PASS", "VIOLATION", "NOT_ASSESSED"]
type Reason = Literal[
    "ERROR",
    "UNAVAILABLE",
    "UNSUPPORTED",
    "SENSOR_NOT_RECORDING",
    "REQUEST_VALUES_OFF",
    "PREEXISTING_EVIDENCE",
    "PARTIAL_CAPTURE",
    "NO_REQUESTS",
    "NO_REQUEST_VALUES",
    "NO_SINK_CHECKS",
    "UNCONFIRMED",
    "OMITTED",
    "CHECK_NOT_RUN",
]

SINK_KIND = "request-input-in-sink"
# BootUI's two other kinds; Runtime Insights answers NOT_APPLICABLE for both
REFUSED_KINDS = ("anonymous-success-on-restricted-route", "anonymous-data-reach")
SINKS_SENSOR = "security-sinks"
# Commands and file paths reach the matcher through their own sensors: with one off, those texts are not compared
SENSORS = (SINKS_SENSOR, "processes", "files")
SINK_ROW_KINDS = frozenset({"SQL text", "command", "file path", "outbound URL", "expression", "template"})
CHECK_ROW_KINDS = frozenset({"weak digest", "weak cipher", "XML parser with external entities"})
MAX_CALL_SITES = 5
MAX_COUNT = 2**63 - 1  # BootUI's counts are Java longs
# ``module:qualname`` as the sensors write it ("?" for an unknown module): code identity, never a value
CALL_SITE = re.compile(r"(?:\?|[\w.\-]{1,200}):[\w.<>]{1,200}")
SIDE_EFFECTS_KEYS = frozenset(
    {
        "available", "unavailableReason", "query", "sensors", "matched", "rows", "omitted", "limitations",
        "requestValueMatching", "unconfirmedSinkMatches", "requestValuesHeld", "requestValueChecksSkipped",
        "requestValueChecks",
    }
)  # fmt: skip
INSIGHTS_KEYS = frozenset(
    {
        "available", "unavailableReason", "query", "requests", "coverage", "checksNotRun", "observations", "omitted",
        "notExercised", "notExercisedOmitted", "limitations", "next", "insufficient", "partial", "evaluatedChecks",
        "completeWindow", "exercisedOwnerCounts",
    }
)  # fmt: skip
# Which of several gaps is named, so that the answer does not depend on the order of applications or processes
_PRECEDENCE: tuple[Reason, ...] = (
    "ERROR",
    "UNAVAILABLE",
    "UNSUPPORTED",
    "SENSOR_NOT_RECORDING",
    "REQUEST_VALUES_OFF",
    "PREEXISTING_EVIDENCE",
    "PARTIAL_CAPTURE",
)


@dataclass(frozen=True, slots=True)
class GateResult:
    """``reason`` is ``-`` unless the kind was not assessed; ``call_sites`` are the first ones of a violation."""

    kind: str
    status: Status
    reason: Reason | Literal["-"] = "-"
    affected: int = 0
    call_sites: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Evidence:
    """What the reports prove. The default proves nothing and passes nothing; a process that sent no evidence is
    ``Evidence(gaps=("ERROR",))``."""

    affected: int = 0
    call_sites: tuple[str, ...] = ()
    gaps: tuple[Reason, ...] = ()
    requests: int = 0
    left_out: int = 0
    values: int = 0
    checks: int = 0
    unconfirmed: int = 0
    omitted: int = 0
    statements: int = 0


class _Gap(Exception):
    def __init__(self, reason: Reason) -> None:
        self.reason: Reason = reason


def kind_problem(kind: str) -> str | None:
    """Why ``kind`` cannot be gated on; None when it can."""
    if kind == SINK_KIND:
        return None
    why = (
        ": sharpit observes no authorization decision, so it cannot tell whether an anonymous request was let through"
        if kind in REFUSED_KINDS
        else ""
    )
    return f"cannot gate on {kind}{why}; supported kinds: {SINK_KIND}"


def read(side_effects: object, insights: object) -> Evidence:
    """The evidence of one application. A proven row is kept whatever else the reports lack."""
    proven = Evidence()
    try:
        report = _report(side_effects, SIDE_EFFECTS_KEYS)
        if report["query"] != SINKS_SENSOR:
            raise _Gap("ERROR")
        proven = _rows(_list(report["rows"]))
        return merge((proven, _counters(report), _window(_report(insights, INSIGHTS_KEYS))))
    except _Gap as gap:
        return merge((proven, Evidence(gaps=(gap.reason,))))


def merge(parts: Iterable[Evidence]) -> Evidence:
    """The sum of ``parts``. A gap of one part is a gap of the sum: a counter that is not known is never added."""
    items = tuple(parts)
    return Evidence(
        affected=sum(part.affected for part in items),
        call_sites=tuple(dict.fromkeys(site for part in items for site in part.call_sites))[:MAX_CALL_SITES],
        gaps=tuple(dict.fromkeys(gap for part in items for gap in part.gaps)),
        requests=sum(part.requests for part in items),
        left_out=sum(part.left_out for part in items),
        values=sum(part.values for part in items),
        checks=sum(part.checks for part in items),
        unconfirmed=sum(part.unconfirmed for part in items),
        omitted=sum(part.omitted for part in items),
    )


def judge(kinds: Sequence[str], evidence: Evidence) -> tuple[GateResult, ...]:
    """One result for each of ``kinds``, in their order."""
    return tuple(_judge(kind, evidence) for kind in kinds)


def evaluate(kinds: Sequence[str], side_effects: object, insights: object) -> tuple[GateResult, ...]:
    """``judge`` over the reports of one application."""
    return judge(kinds, read(side_effects, insights))


def start(side_effects: object, insights: object) -> Reason | None:
    """Why the reports are no clean start of a session, or None: values, checks or rows of before would count as its
    own. Requests without a value to compare do not matter."""
    evidence = read(side_effects, insights)
    if evidence.affected:
        return "PREEXISTING_EVIDENCE"
    if (gap := _gap(evidence)) is not None:
        return gap
    before = evidence.values or evidence.checks or evidence.unconfirmed or evidence.omitted
    return "PREEXISTING_EVIDENCE" if before else None


def _judge(kind: str, evidence: Evidence) -> GateResult:
    if kind != SINK_KIND:
        return GateResult(kind, "NOT_ASSESSED", "CHECK_NOT_RUN" if kind in REFUSED_KINDS else "UNSUPPORTED")
    if evidence.affected:
        return GateResult(kind, "VIOLATION", "-", evidence.affected, evidence.call_sites)
    reason = _gap(evidence) or _shortfall(evidence)
    return GateResult(kind, "PASS") if reason is None else GateResult(kind, "NOT_ASSESSED", reason)


def _gap(evidence: Evidence) -> Reason | None:
    """What kept the checks from running completely."""
    if evidence.gaps:
        return min(evidence.gaps, key=_PRECEDENCE.index)
    return "PARTIAL_CAPTURE" if evidence.left_out else None


def _shortfall(evidence: Evidence) -> Reason | None:
    """What the checks that ran lack for a pass, in BootUI's order."""
    if not evidence.requests:
        return "NO_REQUESTS"
    if not evidence.values:
        return "NO_REQUEST_VALUES"
    if not evidence.checks:
        return "NO_SINK_CHECKS"
    if evidence.unconfirmed:
        return "UNCONFIRMED"
    return "OMITTED" if evidence.omitted else None


def _dict(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _Gap("ERROR")
    return cast(dict[str, Any], value)


def _list(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise _Gap("ERROR")
    return cast(list[Any], value)


def _count(value: object) -> int:
    """A counter; -1 is sharpit's "not known", and a bool or a float is no count."""
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise _Gap("ERROR")
    return value


def _report(value: object, keys: frozenset[str]) -> dict[str, Any]:
    """An available report with exactly the ``keys`` this module knows: a key it does not know may limit the others."""
    report = _dict(value)
    available = report.get("available")
    if type(available) is not bool:
        raise _Gap("ERROR")
    if not available:
        raise _Gap("UNAVAILABLE")
    if keys - report.keys():
        raise _Gap("ERROR")
    if report.keys() - keys:
        raise _Gap("UNSUPPORTED")
    return report


def _rows(rows: list[Any]) -> Evidence:
    """The rows that say request input reached a sink; those of the sensor's security checks do not."""
    affected, sites, gaps = 0, list[str](), list[Reason]()
    for item in rows:
        try:
            row = _dict(item)
            count, kind, site = _count(row.get("count")), row.get("kind"), row.get("callSite")
            if not count or row.get("sensor") != SINKS_SENSOR:
                raise _Gap("ERROR")
            if not isinstance(kind, str) or kind not in SINK_ROW_KINDS | CHECK_ROW_KINDS:
                raise _Gap("UNSUPPORTED")
        except _Gap as gap:
            gaps.append(gap.reason)
            continue
        if kind in SINK_ROW_KINDS:
            affected += count
            if isinstance(site, str) and CALL_SITE.fullmatch(site):
                sites.append(site)
    return Evidence(affected, tuple(sites), tuple(gaps))


def _counters(report: dict[str, Any]) -> Evidence:
    matching = report["requestValueMatching"]
    if type(matching) is not bool:
        raise _Gap("UNSUPPORTED")
    sensors = [_dict(sensor) for sensor in _list(report["sensors"])]
    for name in SENSORS:
        if [sensor.get("state") for sensor in sensors if sensor.get("id") == name] != ["recording"]:
            raise _Gap("SENSOR_NOT_RECORDING")
    if not matching:
        raise _Gap("REQUEST_VALUES_OFF")
    dropped = sum(_count(sensor.get("dropped")) for sensor in sensors if sensor.get("id") == SINKS_SENSOR)
    omitted = _count(report["omitted"])
    if _count(report["matched"]) != len(report["rows"]) + omitted:
        raise _Gap("ERROR")
    return Evidence(
        left_out=dropped + _count(report["requestValueChecksSkipped"]),
        values=_count(report["requestValuesHeld"]),
        checks=_count(report["requestValueChecks"]),
        unconfirmed=_count(report["unconfirmedSinkMatches"]),
        omitted=omitted,
    )


def _window(view: dict[str, Any]) -> Evidence:
    """The session's requests. Only this view says whether one was lost, cleared or left out by the sampling."""
    complete = view["completeWindow"]
    if type(complete) is not bool:
        raise _Gap("UNSUPPORTED")
    if not complete:
        raise _Gap("PARTIAL_CAPTURE")
    requests = _count(view["requests"])
    sources = [_dict(source) for source in _list(view["coverage"])]
    if requests and "http" not in [source.get("source") for source in sources]:
        raise _Gap("ERROR")
    return Evidence(requests=requests, left_out=sum(_count(source.get("dropped")) for source in sources))
