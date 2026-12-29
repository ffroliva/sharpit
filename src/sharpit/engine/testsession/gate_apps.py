"""What the runtime gate reads of the applications of a session, and its one judgment over all of them.

The capture tells ``RuntimeGate`` when an application is installed, started, about to be detached and uninstalled. The
reports are read before the capture is detached, because the sensors of a detached application answer "disabled"; what
the ledger counts after that is added at the end. Only counts, reasons and call sites are kept or sent by a worker,
never a report. Nothing here raises into the host.
"""

from __future__ import annotations

import copy
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast, get_args

from sharpit.engine.collectors.insights.agent_view import Steps, agent_list
from sharpit.engine.collectors.insights.service import insights_service
from sharpit.engine.sensors.gaps import REASONS, UNNAMED
from sharpit.engine.sources import dispatch
from sharpit.engine.testsession.runtime_gate import (
    COUNTS,
    SINK_KIND,
    SINKS_SENSOR,
    Evidence,
    GateResult,
    Reason,
    judge,
    merge,
    read,
    start,
)

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

MAX_ROWS = 500  # the most rows get_side_effects answers with
_PANELS = ("side-effects", "runtime-insights")
_UNAVAILABLE = {"available": False}
# What the reasons of the gate cannot say by themselves
NOTES: Mapping[str, str] = {
    "noApplication": "No application with sharpit was seen: call sharpit.install(app) where the tests import or build"
    " the application.",
    "disabled": "sharpit is off in an application: set SHARPIT_ENABLED=ON for the test run.",
    "unavailable": "The gate reads Side Effects and Runtime Insights: leave SHARPIT_RUNTIME_JOURNAL_ENABLED,"
    " SHARPIT_PANELS_SIDE_EFFECTS_ENABLED and SHARPIT_PANELS_RUNTIME_INSIGHTS_ENABLED at true, and set"
    " SHARPIT_AGENT_SENSORS=processes,files,security-sinks.",
    "uninstalled": "The capture of an application was uninstalled before the session ended: remove the call of"
    " uninstall_capture() from the tests.",
    "ended": "The capture of an application had ended before the session began, by its shutdown or by"
    " uninstall_capture(): start the application in a test.",
    "installedAtStart": "An application was installed while the gate started, and what it did before is not known:"
    " install it before pytest loads the plugin or after.",
    "captureStopped": "Another pytest run in this process took over the capture: start it in a process of its own.",
    "workerMissing": "A worker ended without sending what it recorded: find out why it stopped and run the session"
    " again.",
    "sinksOff": "A known cause of sinksOff is aiohttp: its BaseConnector.connect is a coroutine, and none is watched"
    " beside a tool that listens to handled exceptions, as the sharpit.swallowed-exception gate of this plugin. A"
    " session that imports aiohttp cannot pass.",
}
# A process sends positions in these lists and no name: a declared secret that holds one is masked in all that is sent
_GAPS: tuple[Reason, ...] = get_args(Reason.__value__)
_COUNTS = tuple(sorted(COUNTS))  # a set has another order in each process
_NOTES = tuple(NOTES)


@dataclass
class _App:
    context: SharpitContext | None  # held while its capture runs
    evidence: Evidence | None = None
    gaps: set[Reason] = field(default_factory=set[Reason])
    notes: set[str] = field(default_factory=set[str])
    ledger: Mapping[str, int] = field(default_factory=dict[str, int])
    counted: Mapping[str, int] = field(default_factory=dict[str, int])  # the ledger at the last reading
    ended: bool = False  # its capture had ended before the session, and it has not started since

    def lost(self, reason: Reason, note: str | None = None) -> None:
        self.gaps.add(reason)
        if note is not None:
            self.notes.add(note)

    def read(self, ctx: SharpitContext) -> None:
        if (sensors := ctx.capture.sensors) is not None:
            self.ledger, self.counted = sensors.gaps, dict(sensors.gaps)
        found = read(*_reports(ctx))
        self.evidence = found if self.evidence is None else _latest(self.evidence, found)

    def result(self) -> Evidence:
        late = Counter[str]()
        for name, count in (Counter(self.ledger) - Counter(self.counted)).items():
            late[name if name in REASONS else UNNAMED] += count
        gaps: set[Reason] = {*self.gaps, *(("PARTIAL_CAPTURE",) if late else ())}
        parts = [] if self.evidence is None else [self.evidence]
        return merge([*parts, Evidence(gaps=tuple(gaps), counts=dict(late))] if gaps else parts)


def _latest(before: Evidence, now: Evidence) -> Evidence:
    """Both reports count from the installation, so two readings of one application are never added. The higher count
    stands: a violation seen before the recording was cleared stays one."""
    counts = {name: max(before.counts.get(name, 0), now.counts.get(name, 0)) for name in (*before.counts, *now.counts)}
    return Evidence(tuple({*before.call_sites, *now.call_sites}), tuple({*before.gaps, *now.gaps}), counts)


def _reports(ctx: SharpitContext) -> tuple[object, object]:
    """The answers of get_side_effects and get_runtime_insights, without a request and without their other checks."""
    capture, panels = ctx.capture, ctx.settings.panels
    if capture.journal is None or capture.side_effects is None or not all(panels[name].enabled for name in _PANELS):
        return _UNAVAILABLE, _UNAVAILABLE
    # A copy that runs no check and compares no route: the gate needs the requests and the coverage only
    window = copy.copy(insights_service(ctx))
    window.observations, window.declared_routes = (), None
    view = agent_list(window.report(), SINK_KIND, None, Steps({}, lambda _name: False))
    return capture.side_effects.agent_report(SINKS_SENSOR, MAX_ROWS), view


class RuntimeGate:
    """The applications of this process, one entry each.

    shortcut: an application without a lifespan stays in memory until the session ends, because nothing tells when its
    last request ran; read it after each test if suites that build one per test need less memory.
    """

    def __init__(self) -> None:
        self._apps: dict[str, _App] = {}
        self._lock = threading.RLock()
        self._installs = 0
        known = dispatch.installs()  # before the look, so that none is missed
        for ctx in dispatch.installations():
            if not ctx.activation.enabled:
                self.installed(ctx)
            elif (sensors := ctx.capture.sensors) is not None and not sensors.attached:
                app = self._apps[ctx.context_id] = _App(None, ended=True)
                app.lost("PARTIAL_CAPTURE", "ended")
            else:
                self._guarded(ctx, lambda _app: None)
        self._installs = known  # and each one it is told of from now on

    def _guarded(self, ctx: SharpitContext, action: Callable[[_App], None], *, new: bool = False) -> None:
        """Run ``action`` on the entry of ``ctx``. One that is not known had a life before the session."""
        with self._lock:
            known = self._apps.get(ctx.context_id)
            app = known or self._apps.setdefault(ctx.context_id, _App(ctx))
            try:
                if known is None and not new and (reason := start(*_reports(ctx))) is not None:
                    app.lost(reason)
                action(app)
            except Exception:  # noqa: BLE001 - a report that cannot be read is a gap, never an error of the host
                app.lost("ERROR")

    def installed(self, ctx: SharpitContext) -> None:
        def action(app: _App) -> None:
            if not ctx.activation.enabled:
                app.context = None
                app.lost("UNAVAILABLE", "disabled")

        with self._lock:
            self._installs += 1
            self._guarded(ctx, action, new=True)

    def started(self, ctx: SharpitContext) -> None:
        def action(app: _App) -> None:
            app.context = ctx

        with self._lock:
            if (known := self._apps.get(ctx.context_id)) is not None and known.ended:
                del self._apps[ctx.context_id]  # looked at now as one that is new to the session
            self._guarded(ctx, action)

    def stopping(self, ctx: SharpitContext) -> None:
        """Before anything of the capture is detached."""

        def action(app: _App) -> None:
            app.context = None
            app.read(ctx)

        self._guarded(ctx, action)

    def uninstalled(self, ctx: SharpitContext) -> None:
        self._guarded(ctx, lambda app: app.lost("PARTIAL_CAPTURE", "uninstalled"))

    def facts(self) -> dict[str, Any]:
        """What this process sends or judges: the sum over its applications, None without one."""
        with self._lock:
            # by another thread, after __init__ asked for them and before an install tells this gate
            passed_over = dispatch.runtime_gate() is self and dispatch.installs() != self._installs
            for ctx in dispatch.installations() if passed_over else ():
                self._apps.setdefault(ctx.context_id, _App(ctx))  # a violation in one that is not gone still stands
            for app in self._apps.values():
                if (ctx := app.context) is not None:
                    self._guarded(ctx, lambda app, ctx=ctx: app.read(ctx))
            parts = [app.result() for app in self._apps.values()]
            notes = {note for app in self._apps.values() for note in app.notes}
        if passed_over:
            parts.append(Evidence(gaps=("PARTIAL_CAPTURE",)))
            notes.add("installedAtStart")
        if dispatch.runtime_gate() is not self:
            parts.append(Evidence(gaps=("PARTIAL_CAPTURE",)))
            notes.add("captureStopped")
        return {"evidence": _sent(merge(parts)) if parts else None, "notes": sorted(map(_NOTES.index, notes))}


def _sent(evidence: Evidence) -> dict[str, Any]:
    return {
        "callSites": list(evidence.call_sites),
        "gaps": [_GAPS.index(gap) for gap in evidence.gaps],
        "counts": [evidence.counts.get(name) for name in _COUNTS],
    }


def _named[Name: str](positions: object, names: tuple[Name, ...]) -> tuple[Name, ...] | None:
    """The names at the positions another process sent; None when one of them is no position of the list."""
    if type(positions) is not list:
        return None
    given = cast("list[Any]", positions)
    if any(type(at) is not int or not 0 <= at < len(names) for at in given):
        return None
    return tuple([names[at] for at in cast("list[int]", given)])


def _received(sent: object) -> Evidence:
    """The evidence a process sent; ``merge`` judges its values."""
    if type(sent) is not dict:
        return Evidence(gaps=("ERROR",))
    fields = cast("dict[str, Any]", sent)
    sites, sent_counts = fields.get("callSites"), fields.get("counts")
    counts = cast("list[Any]", sent_counts if type(sent_counts) is list else [])
    if type(sites) is not list or len(counts) != len(_COUNTS):
        return Evidence(gaps=("ERROR",))
    gaps: tuple[Reason, ...] | None = _named(fields.get("gaps"), _GAPS)
    if gaps is None:
        gaps = ("ERROR",)
    counted = {name: count for name, count in zip(_COUNTS, counts, strict=True) if count is not None}
    return Evidence(tuple(cast("list[Any]", sites)), gaps, counted)


def judge_session(kinds: Sequence[str], sent: Iterable[object], missing: int) -> tuple[GateResult, ...]:
    """One result for each kind over what every process sent (``RuntimeGate.facts``) and ``missing`` ones did not."""
    parts: list[Evidence] = []
    notes: set[str] = set()
    for facts in [*sent, *[None] * missing]:
        if type(facts) is not dict:
            parts.append(Evidence(gaps=("ERROR",)))
            notes.add("workerMissing")
            continue
        given = cast("dict[str, Any]", facts)
        if (told := _named(given.get("notes"), _NOTES)) is None:
            parts.append(Evidence(gaps=("ERROR",)))
        notes.update(told or ())
        if given.get("evidence", 0) is not None:  # None: a process that ran no application
            parts.append(_received(given.get("evidence")))
    if not parts:
        parts.append(Evidence(gaps=("NO_REQUESTS",)))
        notes.add("noApplication")
    merged = merge(parts)
    if merged.counts.get("sinksOff"):
        notes.add("sinksOff")
    if "UNAVAILABLE" in merged.gaps:
        notes.add("unavailable")
    texts = tuple(text for name, text in NOTES.items() if name in notes)
    return tuple(replace(result, details=(*result.details, *texts)) for result in judge(kinds, merged))
