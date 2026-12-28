"""The runtime gate: did request input reach a sink during the session (BootUI 2.8.0, ``CiRuntimeGate``).

``read`` turns the answers of ``get_side_effects`` (query ``security-sinks``) and ``get_runtime_insights`` of one
application into ``Evidence``, ``merge`` adds the evidence of several applications or processes, and ``judge`` judges
the sum once. A proven observation is a violation, whatever else is wrong. A pass says that request input was observed,
that none reached a watched sink and that nothing known was missed; every known gap leaves the kind not assessed, and
what cannot be known is written beside the pass. Nothing here raises on a report it cannot read.

The proof that request input was observed is ``requestValueSqlChecks``: SQL statements compared with a value of the
request that ran them. ``requestValueChecks`` alone is none, because it counts every text compared, also one the
framework hands over (FastAPI opens the source file of a handler on its first request).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast, get_args

type Status = Literal["PASS", "VIOLATION", "NOT_ASSESSED"]
# In this order of precedence: which of several is named does not depend on the order of applications or processes
type Reason = Literal[
    "ERROR",
    "UNAVAILABLE",
    "UNSUPPORTED",
    "SENSOR_NOT_RECORDING",
    "REQUEST_VALUES_OFF",
    "SQL_NOT_RECORDED",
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
        "requestValueChecks", "requestValueSqlChecks", "requestValuesTooShort", "requestValueGaps", "sqlNotRecorded",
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
    "SQL_NOT_RECORDED": "SQL that is not recorded was not compared: run it through SQLAlchemy 2.0 or sqlite3.connect"
    " with SQL Trace on for each source named below.",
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
# What does not record SQL -> what to do, for each name of ``sqlNotRecorded``
_DRIVER = "statements sent through it beside SQLAlchemy are not recorded"
_SQL: Mapping[str, str] = {
    "sql-trace": "SQL Trace is off: set SHARPIT_SQL_TRACE_ENABLED=true and switch its panel on",
    "sqlalchemy": "its statements are not recorded: use SQLAlchemy 2.0 or later and do not suspend the capture",
    "sqlite3": "a connection may not be recorded: set SHARPIT_SQL_TRACE_SQLITE3_ENABLED=true and install sharpit before"
    " a connection is opened or sqlite3.connect is imported by name",
    "sqlalchemy-raw-connection": "statements of a raw_connection() are not recorded: use the engine's own connection",
    **dict.fromkeys(
        ("aiosqlite", "asyncpg", "psycopg", "psycopg2", "pymysql", "MySQLdb", "oracledb", "pyodbc"), _DRIVER
    ),
}
# Each cause of PARTIAL_CAPTURE: the keys of ``requestValueGaps``, then what the two answers say elsewhere
_REPORTED_CAUSES: Mapping[str, str] = {
    "tableFull": "requests held no value because 128 others did: run fewer at once",
    "valuesTooLong": "values longer than 256 characters: send shorter ones",
    "valuesOverCount": "values past the first 32 of a request: send fewer",
    "pairsSkipped": "query strings or parameters too long, too many or not decodable: send fewer or valid ones",
    "expired": "requests that ran for over 60 seconds: make them shorter",
    "partial": "texts over 16 KB, compared in their first part only: use a shorter one",
    "overflow": "texts with more than 8 matches: send a value that occurs less often",
    "stopped": "requests that reached the limit of 256 compared texts: do less in one request",
    "busy": "texts not compared while another of the same request was: run them one after the other",
    "refusedHandoff": "matches in work outside the endpoint and its dependencies: look at it by hand",
    "dropped": "matches dropped because a buffer was full: run fewer requests",
    "notKept": "matches not kept because there were too many different ones: run fewer tests",
    "errors": "internal errors of sharpit: report them",
    "requestsNotSampled": "requests left out by the sampling: set SHARPIT_RUNTIME_JOURNAL_SAMPLING_ENABLED=false",
    "late": "texts of work that ran after its response: wait for the work before the endpoint returns",
    "notReported": "texts that held the value of a parameter named like a credential, for which no row is given: look"
    " at them by hand, or rename the parameter",
    "credentialsNotCompared": "values of a parameter named like a credential that were too long or too many: send"
    " shorter or fewer ones",
    "sinksOff": "sinks that could not be watched: the sensor security-sinks says why in get_side_effects",
    "unread": "calls of a watched client or template library that could not be read: the sensor security-sinks says why"
    " in get_side_effects",
    "interrupted": "interruption: a sensor was off for a time, or the recording was cleared; keep them on for the"
    " session",
}  # fmt: skip
_CAUSES: Mapping[str, str] = {
    **_REPORTED_CAUSES,
    "sinkRowsDropped": "security-sinks rows dropped because a buffer was full: run fewer requests",
    "checksSkipped": "skipped comparisons whose cause is not told: read the limitations of get_side_effects",
    "window": "session window that is not complete: requests were lost, cleared or left out by the sampling; set"
    " SHARPIT_RUNTIME_JOURNAL_MAX_EVENTS higher and the sampling off",
    "eventsDropped": "events the runtime journal dropped: set SHARPIT_RUNTIME_JOURNAL_MAX_EVENTS higher",
}
_MEASURES = (
    "affected", "requests", "values", "checks", "sqlChecks", "tooShort", "unconfirmed", "omitted", "sqlOutside",
)  # fmt: skip
COUNTS = frozenset({*_MEASURES, *_CAUSES})


@dataclass(frozen=True, slots=True)
class GateResult:
    """``reason`` is ``-`` unless the kind was not assessed; ``call_sites`` are the first ones of a violation.

    ``details`` are plain sentences: what to do about every gap, and beside a pass what was not compared. They hold
    fixed text, counts and names of closed lists, never a value, an SQL text or a path.
    """

    kind: str
    status: Status
    reason: Reason | Literal["-"] = "-"
    affected: int = 0
    call_sites: tuple[str, ...] = ()
    details: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Evidence:
    """What the reports prove. ``counts`` holds every name of ``COUNTS``; one may be missing only beside a gap, so an
    empty evidence proves nothing. A process that sent no evidence is ``Evidence(gaps=("ERROR",))``."""

    call_sites: tuple[str, ...] = ()
    gaps: tuple[Reason, ...] = ()
    unrecorded: tuple[str, ...] = ()  # what does not record SQL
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
    another process is rebuilt from what that process sent, and -1 added to 1 is no zero."""
    return _add([part if _sound(part) else Evidence(gaps=("ERROR",)) for part in parts])


def _add(parts: Sequence[Evidence]) -> Evidence:
    counts: dict[str, int] = {}
    for part in parts:
        for name, count in part.counts.items():
            counts[name] = counts.get(name, 0) + count
    return Evidence(
        tuple(sorted({site for part in parts for site in part.call_sites})[:MAX_CALL_SITES]),
        tuple(sorted({gap for part in parts for gap in part.gaps}, key=_REASONS.index)),
        tuple(sorted({name for part in parts for name in part.unrecorded})),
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
    if any(type(names) is not tuple for names in (part.gaps, part.call_sites, part.unrecorded)):
        return False
    given: object = part.counts
    if type(given) is not dict:
        return False
    counts = cast("dict[Any, Any]", given)
    if any(type(count) is not int or count < 0 for count in counts.values()):
        return False
    texts: tuple[Any, ...] = (*part.gaps, *part.call_sites, *part.unrecorded)
    return (
        all(type(text) is str for text in texts)
        and set(part.gaps) <= set(_REASONS)
        and set(part.unrecorded) <= _SQL.keys()
        and all(CALL_SITE.fullmatch(site) for site in part.call_sites)
        and (counts.keys() <= COUNTS if part.gaps else counts.keys() == COUNTS)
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
    return GateResult(kind, "PASS", details=_passed(counts))


def _gaps(evidence: Evidence) -> list[Reason]:
    """What kept the checks from running completely, the one to name first."""
    found: set[Reason] = {*evidence.gaps}
    if evidence.unrecorded:
        found.add("SQL_NOT_RECORDED")
    if any(evidence.counts.get(cause) for cause in _CAUSES):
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
        if reason == "SQL_NOT_RECORDED":
            told += [f"{name}: {_SQL[name]}." for name in evidence.unrecorded]
        if reason == "PARTIAL_CAPTURE":
            told += [f"{count} {text}." for cause, text in _CAUSES.items() if (count := evidence.counts.get(cause))]
    return tuple(told)


def _passed(counts: Mapping[str, int]) -> tuple[str, ...]:
    return (
        f"{counts['values']} path and query values of {counts['requests']} requests were compared with"
        f" {counts['checks']} texts, {counts['sqlChecks']} of them SQL statements, and none reached a watched sink as"
        " it was sent.",
        f"Not compared, so not covered by this pass: {counts['tooShort']} values shorter than 4 characters; request"
        " bodies, form fields, headers, cookies and WebSocket messages; a value the application decoded, trimmed or"
        " changed before it used it; work without the request's context, such as a thread of its own;"
        f" at least {counts['sqlOutside']} SQL statements that ran outside a request; requests another middleware"
        " answered before sharpit; and everything no test called.",
        "SQL is compared where it runs through SQLAlchemy or sqlite3.connect. sharpit tells when an application uses"
        f" {', '.join(name for name in _SQL if _SQL[name] == _DRIVER)} beside SQLAlchemy, from the first request after"
        " its import; it cannot tell for another driver, for pyodbc or an earlier psycopg2 connection beside an engine"
        " that uses the same driver, or for a driver connection reached through a SQLAlchemy connection.",
    )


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


def _names(value: object, known: Iterable[str] | None = None) -> list[str]:
    """A list of text; one of another type, or a name that is not ``known``, is of a version this does not know."""
    if type(value) is not list:
        raise _Gap("UNSUPPORTED")
    names = cast("list[Any]", value)
    if any(type(name) is not str or (known is not None and name not in known) for name in names):
        raise _Gap("UNSUPPORTED")
    return names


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
    for item in cast("list[Any]", rows) if type(rows) is list else ():  # ``_counters`` tells of rows that are no list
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
        if kind in SINK_ROW_KINDS:
            affected += count
            if type(site) is str and CALL_SITE.fullmatch(site):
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
    causes = _dict(report["requestValueGaps"])
    if causes.keys() - _REPORTED_CAUSES.keys():
        raise _Gap("UNSUPPORTED")
    told = {cause: _count(causes.get(cause)) for cause in _REPORTED_CAUSES}
    skipped = 0 if told["sinksOff"] else _count(report["requestValueChecksSkipped"])  # not known beside a sink off
    dropped = sum(_count(sensor.get("dropped")) for sensor in sensors if sensor.get("id") == SINKS_SENSOR)
    return Evidence(
        unrecorded=tuple(_names(_list(report["sqlNotRecorded"]), _SQL)),
        counts={
            **told,
            "sinkRowsDropped": 0 if told["dropped"] else dropped,
            "checksSkipped": 0 if any(told.values()) else skipped,
            "values": _count(report["requestValuesHeld"]),
            "checks": _count(report["requestValueChecks"]),
            "sqlChecks": _count(report["requestValueSqlChecks"]),
            "tooShort": _count(report["requestValuesTooShort"]),
            "unconfirmed": _count(report["unconfirmedSinkMatches"]),
            "omitted": omitted,
        },
    )


def _window(value: object) -> Evidence:
    """The session's requests. Only this view says whether one was lost, cleared or left out by the sampling."""
    view = _report(value, INSIGHTS_KEYS)
    _names(view["evaluatedChecks"])
    complete = view["completeWindow"]
    if type(complete) is not bool:
        raise _Gap("UNSUPPORTED")
    requests = _count(view["requests"])
    sources = [_dict(source) for source in _list(view["coverage"])]
    if requests and "http" not in [source.get("source") for source in sources]:
        raise _Gap("ERROR")
    outside = ("unlinked", "byExecutionId", "byTraceId")
    return Evidence(
        counts={
            "requests": requests,
            "window": int(not complete),
            "eventsDropped": sum(_count(source.get("dropped")) for source in sources),
            "sqlOutside": sum(
                _count(source.get(key)) for source in sources if source.get("source") == "sql" for key in outside
            ),
        }
    )
