"""The runtime gate: did request input reach a sink during the session (BootUI 2.8.0, ``CiRuntimeGate``).

``read`` turns the answers of ``get_side_effects`` (query ``security-sinks``) and ``get_runtime_insights`` of one
application into ``Evidence``, ``merge`` adds the evidence of several applications or processes, and ``judge`` judges
the sum once. A proven observation is a violation, whatever else is wrong. A pass says that none of the texts that were
compared held a path or query value of its request as it was sent, and names the calls (``WATCHED``). Every reason in
the ledger of the sensors (``engine/sensors/gaps.py``) leaves the kind not assessed, a name this module does not know
included. What no session watches is a limit: ``LIMITS`` stands whole beside each pass. Nothing here raises on a report
it cannot read.

The proof that request input was observed is ``requestValueSqlChecks``: SQL statements compared with a value of the
request that ran them. ``requestValueChecks`` alone is none, because it counts every text compared, also one the
framework hands over (FastAPI opens the source file of a handler on its first request).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple, TypeGuard, cast, get_args

from sharpit.engine import sqla
from sharpit.engine.sensors import files, processes
from sharpit.engine.sensors.gaps import REASONS, UNNAMED, why
from sharpit.engine.sensors.sinks import MAX_LENGTH, MIN_LENGTH, clients, matcher, text

type Status = Literal["PASS", "VIOLATION", "NOT_ASSESSED"]
# In this order of precedence: which of several is named does not depend on the order of applications or processes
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
_REASONS: tuple[Reason, ...] = get_args(Reason.__value__)

SINK_KIND = "request-input-in-sink"
# BootUI's two other kinds; Runtime Insights answers NOT_APPLICABLE for both
REFUSED_KINDS = ("anonymous-success-on-restricted-route", "anonymous-data-reach")
SINKS_SENSOR = "security-sinks"
# Commands and file paths reach the matcher through their own sensors: with one off, those texts are not compared
SENSORS = (SINKS_SENSOR, "processes", "files")
# The calls whose texts are compared, each named beside the sink that compares it
WATCHED = (*sqla.WATCHED, *processes.WATCHED, *files.WATCHED, *matcher.WATCHED, *text.WATCHED, *clients.WATCHED)


class Limit(NamedTuple):
    """What no session compares. The ``id`` is stable: reports and documents refer to it."""

    id: str
    text: str


# Printed whole beside every pass; docs/decisions/runtime-gate.md has the same table, with the reason of each. What the
# ledger counts is no limit: tests/fastapi/test_runtime_gate_limits.py passes through each one
LIMITS = (
    Limit("short-values", "a value of 1 to 3 characters is not compared"),
    Limit("parameter-names", "the name of a parameter is not compared"),
    Limit("headers-and-bodies", "headers, cookies, bodies and form values are not compared"),
    Limit("changed-values", "a value that the application or a library changed before the call is not recognized"),
    Limit("stored-values", "a value that was stored and is used by a later request is not recognized"),
    Limit("early-path-values", "a path value is not compared before its route is found, as in a middleware"),
    Limit("copied-scope", "a path value is not read when a middleware gives the router a copy of the ASGI scope"),
    Limit("websockets", "the values of a WebSocket are not compared"),
    Limit(
        "no-request-context",
        "work without the context of its request, or after the application was shut down, is not compared",
    ),
    Limit("mounted-applications", "a mounted application with a sharpit of its own is judged by its own reports only"),
    Limit("applications-without-sharpit", "an application without sharpit is not seen, whatever its requests do"),
    Limit(
        "other-arguments",
        "the environment, working directory and input of a command, and the headers and body of an outbound call, are"
        " not compared",
    ),
    Limit(
        "file-calls",
        "a file call that is not listed, as one that lists, creates, links or removes a directory, and a file that C"
        " code opens, as a database file, are not compared",
    ),
    Limit(
        "imports",
        "the path of a module that is imported from the interpreter's own folders is not compared, except the"
        " temporary name, which ends in a number, under which a first import writes its bytecode file",
    ),
    Limit(
        "spawned-child",
        "on POSIX, a command that os.spawn* starts, or os.exec* after os.fork, is not compared: it starts in the child",
    ),
    Limit(
        "sqlite3-connections",
        "a connection of sqlite3.dbapi2.connect or sqlite3.Connection, a cursor made by sqlite3.Cursor, and a method called"
        " by the name of these classes, as sqlite3.Connection.execute(connection, sql), are not recorded",
    ),
    Limit(
        "drivers-inside-sqlalchemy",
        "a driver called in a listener of SQLAlchemy, and a sqlite3, psycopg2 or pyodbc cursor taken out of one of its"
        " connections, are not recorded",
    ),
    Limit(
        "drivers-beside-an-engine",
        "while an engine of the same driver is in memory, also a closed one, a pyodbc connection beside it, and a"
        " psycopg2 connection opened before the driver was first watched, are not recorded",
    ),
    Limit("other-drivers", "a database driver that sharpit does not know is not recorded"),
    Limit(
        "other-templates",
        "a template engine other than Jinja2, a template that a loader returns, and a text compiled under a file name"
        " of its own are not compared",
    ),
    Limit("replaced-functions", "a watched function that is replaced and put back between two looks is not noticed"),
)
SINK_ROW_KINDS = frozenset({"SQL text", "command", "file path", "outbound URL", "expression", "template"})
CHECK_ROW_KINDS = frozenset({"weak digest", "weak cipher", "XML parser with external entities"})
MAX_CALL_SITES = 5
MAX_COUNT = 2**63 - 1  # BootUI's counts are Java longs
# ``module:qualname`` as the sensors write it ("?" for an unknown module): code identity, never a value
CALL_SITE = re.compile(r"(?:\?|[\w.\-]{1,200}):[\w.<>]{1,200}")
SIDE_EFFECTS_KEYS = frozenset(
    {
        "available", "unavailableReason", "query", "sensors", "matched", "rows", "omitted", "limitations",
        "requestValueMatching", "unconfirmedSinkMatches", "requestsWithValues", "requestValuesHeld",
        "requestValueChecksSkipped", "requestValueChecks", "requestValueSqlChecks", "requestValuesTooShort",
        "requestValueGaps", "requestsNotSampled",
    }
)  # fmt: skip
INSIGHTS_KEYS = frozenset(
    {
        "available", "unavailableReason", "query", "requests", "coverage", "checksNotRun", "observations", "omitted",
        "notExercised", "notExercisedOmitted", "limitations", "next", "insufficient", "partial", "evaluatedChecks",
        "completeWindow", "exercisedOwnerCounts",
    }
)  # fmt: skip

# What to do about each code
_ACTIONS: Mapping[Reason, str] = {
    "ERROR": "An answer is missing, incomplete or contradicts itself: check that every application and worker served"
    " get_side_effects and get_runtime_insights, with the runtime journal on, and run the session again.",
    "UNAVAILABLE": "Side Effects or Runtime Insights is not available in the application: switch the runtime journal"
    " and the sensors processes, files and security-sinks on.",
    "UNSUPPORTED": "An answer holds something this version of the gate does not know: use the same version of sharpit"
    " in the application and in the gate.",
    "SENSOR_NOT_RECORDING": "A sensor does not record: set SHARPIT_AGENT_SENSORS=processes,files,security-sinks.",
    "REQUEST_VALUES_OFF": "Request values are not compared: set SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true.",
    "PREEXISTING_EVIDENCE": "The application had observations before the session: start it again for the session.",
    "PARTIAL_CAPTURE": "Part of what the requests did was not compared: remove each cause named below and run the"
    " session again.",
    "NO_REQUESTS": "No request was recorded: run tests that call the application.",
    "NO_REQUEST_VALUES": "No request brought a value to compare: call a route with a path or query value of 4 to 256"
    " characters.",
    "NO_SINK_CHECKS": "No SQL statement was compared with a request value: call a route that takes a path or query"
    " value of 4 to 256 characters and runs a statement; an application without a database cannot pass.",
    "UNCONFIRMED": "A request value also stands in the text of a statement or another sink, which may be chance: send"
    " a second request with another value, one that is no word of the statement.",
    "OMITTED": "The answer leaves out observations: ask get_side_effects for more rows (limit 500).",
    "CHECK_NOT_RUN": "The check does not run in sharpit: remove the kind.",
}
_MEASURES = frozenset(
    {
        "affected", "requests", "requestsWithValues", "values", "tooShort", "checks", "sqlChecks", "unconfirmed",
        "omitted",
    }
)  # fmt: skip
_NOT_SAMPLED = "requestsNotSampled"
# The ledger, and what only the other figures of the two answers can tell
_LOST: Mapping[str, tuple[str, str]] = {
    "window": ("session windows lost, cleared or did not sample a request", "keep every request in the journal"),
    "eventsDropped": ("events were dropped by the runtime journal", "set SHARPIT_RUNTIME_JOURNAL_MAX_EVENTS higher"),
    "samplingUnknown": (
        "applications cannot tell how many requests the request sampling left out",
        why(_NOT_SAMPLED)[1],
    ),
    **REASONS,
}
COUNTS = _MEASURES | _LOST.keys()


@dataclass(frozen=True, slots=True)
class GateResult:
    """``reason`` is ``-`` unless the kind was not assessed; ``call_sites`` are the first ones of a violation.

    ``details`` are plain sentences: what to do about every gap, and beside a pass what was compared, then every limit.
    They hold fixed text, counts and names of closed lists, never a value, an SQL text or a path.
    """

    kind: str
    status: Status
    reason: Reason | Literal["-"] = "-"
    affected: int = 0
    call_sites: tuple[str, ...] = ()
    details: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Evidence:
    """What the reports prove. ``counts`` holds every measure, which may be missing only beside a gap, so an empty
    evidence proves nothing, and each reason of the ledger that happened. A process that sent no evidence is
    ``Evidence(gaps=("ERROR",))``."""

    call_sites: tuple[str, ...] = ()
    gaps: tuple[Reason, ...] = ()
    counts: Mapping[str, int] = field(default_factory=dict[str, int])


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
    """The evidence of one application. A proven row is kept whatever else the reports hold or lack."""
    parts = [_rows(side_effects)]
    for part, report in ((_counters, side_effects), (_window, insights)):
        try:
            parts.append(part(report))
        except _Gap as gap:
            parts.append(Evidence(gaps=(gap.reason,)))
    return _add(parts)


def merge(parts: Iterable[Evidence]) -> Evidence:
    """The sum of ``parts``. A gap of one part is a gap of the sum, and so is a part that is not sound: one from
    another process is rebuilt from what that process sent, and -1 added to 1 is no zero. Its violations count."""
    return _add([part if _sound(part) else _proven(part) for part in parts])


def _proven(part: Evidence) -> Evidence:
    """The violations of a part that is not sound: what is wrong beside them does not disprove them."""
    counts: object = part.counts
    affected = cast("dict[Any, Any]", counts).get("affected") if type(counts) is dict else None
    if type(affected) is not int or affected <= 0:
        return Evidence(gaps=("ERROR",))
    given: Any = part.call_sites if type(part.call_sites) in (list, tuple) else ()
    sites = [site for site in given if _is_site(site)]
    return Evidence(tuple(sites), ("ERROR",), {"affected": affected})


def _is_site(site: object) -> TypeGuard[str]:
    return type(site) is str and CALL_SITE.fullmatch(site) is not None


def _add(parts: Sequence[Evidence]) -> Evidence:
    counts: dict[str, int] = {}
    for part in parts:
        for name, count in part.counts.items():
            counts[name] = counts.get(name, 0) + count
    return Evidence(
        tuple(sorted({site for part in parts for site in part.call_sites})[:MAX_CALL_SITES]),
        tuple(sorted({gap for part in parts for gap in part.gaps}, key=_REASONS.index)),
        counts,
    )


def judge(kinds: Sequence[str], evidence: Evidence) -> tuple[GateResult, ...]:
    """One result for each of ``kinds``, in their order."""
    checked = merge((evidence,))
    return tuple(_judge(kind, checked) for kind in kinds)


def evaluate(kinds: Sequence[str], side_effects: object, insights: object) -> tuple[GateResult, ...]:
    """``judge`` over the reports of one application."""
    return judge(kinds, read(side_effects, insights))


def start(side_effects: object, insights: object) -> Reason | None:
    """Why the reports are no clean start of a session, or None: values, checks or rows of before would count as its
    own. Requests without a value to compare do not matter."""
    evidence = read(side_effects, insights)
    if evidence.counts.get("affected"):
        return "PREEXISTING_EVIDENCE"
    if gaps := _gaps(evidence):
        return gaps[0]
    before = any(evidence.counts[name] for name in ("values", "checks", "unconfirmed", "omitted"))
    return "PREEXISTING_EVIDENCE" if before else None


def _sound(part: Evidence) -> bool:
    """Whether every field has the type and range ``read`` gives it."""
    given: object = part.counts
    if type(part.gaps) is not tuple or type(part.call_sites) is not tuple or type(given) is not dict:
        return False
    counts = cast("dict[Any, Any]", given)
    if any(type(count) is not int or count < 0 for count in counts.values()):
        return False
    return (
        all(type(gap) is str and gap in _REASONS for gap in part.gaps)
        and all(_is_site(site) for site in part.call_sites)
        and counts.keys() <= COUNTS
        and (bool(part.gaps) or counts.keys() >= _MEASURES)
    )


def _judge(kind: str, evidence: Evidence) -> GateResult:
    if (problem := kind_problem(kind)) is not None:
        reason: Reason = "CHECK_NOT_RUN" if kind in REFUSED_KINDS else "UNSUPPORTED"
        return GateResult(kind, "NOT_ASSESSED", reason, details=(problem,))
    counts = evidence.counts
    gaps = _gaps(evidence)
    if affected := counts.get("affected", 0):
        details = (
            "Request input reached a sink: bind or check it where the call sites name.",
            *_details(gaps, evidence),
        )
        return GateResult(kind, "VIOLATION", "-", affected, evidence.call_sites, details)
    if gaps := gaps or _shortfalls(counts):
        return GateResult(kind, "NOT_ASSESSED", gaps[0], details=_details(gaps, evidence))
    return GateResult(
        kind, "PASS", details=(_passed(counts), *(f"Limit {limit.id}: {limit.text}." for limit in LIMITS))
    )


def _passed(counts: Mapping[str, int]) -> str:
    return (
        f"{counts['values']} held values ({MIN_LENGTH} to {MAX_LENGTH} characters) of {counts['requestsWithValues']}"
        f" requests were compared with {counts['checks']} texts of their own request, {counts['sqlChecks']} of them SQL"
        " statements; none of the compared texts contained one as it was sent."
        f" {counts['tooShort']} shorter values were not compared. Watched: {', '.join(WATCHED)}."
        " Calls that are not listed or were not made are not judged. Limits: sharpit docs decision-runtime-gate."
    )


def _gaps(evidence: Evidence) -> list[Reason]:
    """What kept the checks from running completely, the one to name first."""
    found: set[Reason] = {*evidence.gaps}
    if any(count for name, count in evidence.counts.items() if name not in _MEASURES):
        found.add("PARTIAL_CAPTURE")
    return sorted(found, key=_REASONS.index)


def _shortfalls(counts: Mapping[str, int]) -> list[Reason]:
    """What the checks that ran lack for a pass, in BootUI's order."""
    if not counts["requests"]:
        return ["NO_REQUESTS"]
    if not counts["values"]:
        return ["NO_REQUEST_VALUES"]
    if not counts["checks"] or not counts["sqlChecks"]:
        return ["NO_SINK_CHECKS"]
    unsure: tuple[tuple[str, Reason], ...] = (("unconfirmed", "UNCONFIRMED"), ("omitted", "OMITTED"))
    return [reason for count, reason in unsure if counts[count]]


def _details(reasons: Iterable[Reason], evidence: Evidence) -> tuple[str, ...]:
    told: list[str] = []
    for reason in reasons:
        told.append(f"{reason}: {_ACTIONS[reason]}")
        if reason == "PARTIAL_CAPTURE":
            lost = [(name, count, *_LOST[name]) for name in _LOST if (count := evidence.counts.get(name))]
            told += [f"{name}: {count} {what}; {action}." for name, count, what, action in lost]
    return tuple(told)


def _dict(value: object) -> dict[str, Any]:
    if type(value) is not dict:
        raise _Gap("ERROR")
    return cast("dict[str, Any]", value)


def _list(value: object) -> list[Any]:
    if type(value) is not list:
        raise _Gap("ERROR")
    return cast("list[Any]", value)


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


def _rows(report: object) -> Evidence:
    """The rows that say request input reached a sink; those of the sensor's security checks do not. Read before
    anything else of the report, and each by itself."""
    affected, sites, gaps = 0, set[str](), set[Reason]()
    rows = cast("dict[str, Any]", report).get("rows") if type(report) is dict else None
    for item in cast(list[Any], rows) if type(rows) is list else ():  # ``_counters`` tells of rows that are no list
        try:
            row = _dict(item)
            count, kind, site = _count(row.get("count")), row.get("kind"), row.get("callSite")
            if not count or row.get("sensor") != SINKS_SENSOR:
                raise _Gap("ERROR")
            if type(kind) is not str or kind not in SINK_ROW_KINDS | CHECK_ROW_KINDS:
                raise _Gap("UNSUPPORTED")
        except _Gap as gap:
            gaps.add(gap.reason)
            continue
        if kind not in SINK_ROW_KINDS:
            continue
        affected += count
        if _is_site(site):
            sites.add(site)
    return Evidence(tuple(sites), tuple(gaps), counts={"affected": affected})


def _counters(value: object) -> Evidence:
    report = _report(value, SIDE_EFFECTS_KEYS)
    if report["query"] != SINKS_SENSOR:
        raise _Gap("ERROR")
    matching = report["requestValueMatching"]
    if type(matching) is not bool:
        raise _Gap("UNSUPPORTED")
    sensors = [_dict(sensor) for sensor in _list(report["sensors"])]
    for name in SENSORS:
        if [sensor.get("state") for sensor in sensors if sensor.get("id") == name] != ["recording"]:
            raise _Gap("SENSOR_NOT_RECORDING")
    if not matching:
        raise _Gap("REQUEST_VALUES_OFF")
    omitted = _count(report["omitted"])
    if _count(report["matched"]) != len(_list(report["rows"])) + omitted:
        raise _Gap("ERROR")
    counts = {
        "requestsWithValues": _count(report["requestsWithValues"]),
        "values": _count(report["requestValuesHeld"]),
        "tooShort": _count(report["requestValuesTooShort"]),  # a stated limit: any count of them passes
        "checks": _count(report["requestValueChecks"]),
        "sqlChecks": _count(report["requestValueSqlChecks"]),
        "unconfirmed": _count(report["unconfirmedSinkMatches"]),
        "omitted": omitted,
    }
    ledger = Counter[str]()
    for name, count in _dict(report["requestValueGaps"]).items():
        ledger[name if name in REASONS else UNNAMED] += _count(count)
    if type(skipped := report["requestValueChecksSkipped"]) is not int or bool(skipped) is not any(ledger.values()):
        raise _Gap("ERROR")
    lost = [_count(sensor.get("dropped")) for sensor in sensors if sensor.get("id") == SINKS_SENSOR]
    ledger["dropped"] = max(ledger["dropped"], *lost)
    if (not_sampled := report[_NOT_SAMPLED]) is None:
        ledger["samplingUnknown"] = 1
    else:
        ledger[_NOT_SAMPLED] = max(ledger[_NOT_SAMPLED], _count(not_sampled))
    return Evidence(counts=counts | ledger)


def _window(value: object) -> Evidence:
    """The session's requests. Only this view says whether one was lost, cleared or left out by the sampling."""
    view = _report(value, INSIGHTS_KEYS)
    ran = view["evaluatedChecks"]
    if type(ran) is not list or any(type(name) is not str for name in cast("list[Any]", ran)):
        raise _Gap("UNSUPPORTED")
    complete = view["completeWindow"]
    if type(complete) is not bool:
        raise _Gap("UNSUPPORTED")
    requests = _count(view["requests"])
    sources = [_dict(source) for source in _list(view["coverage"])]
    if requests and "http" not in [source.get("source") for source in sources]:
        raise _Gap("ERROR")
    return Evidence(
        counts={
            "requests": requests,
            "window": int(not complete),
            "eventsDropped": sum(_count(source.get("dropped")) for source in sources),
        }
    )
