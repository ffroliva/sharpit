"""Profile resources (BootUI ``ResourceProfileService``): a session starts only when it is asked for, and its samples
are reported by route, compared with a baseline. Reading the status starts nothing.

The per-route rows are HTTP Exchanges evidence: while that panel is off each read keeps the session's totals and
withholds the rows, saying why. The last finished report and its baseline are kept whole, no route or frame cut. The
baseline is the pinned report, or without a pin the report before the last one; both belong to one application.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sharpit.engine.collectors.insights.resource_profile import report, sampler
from sharpit.engine.collectors.insights.resource_profile.attribution import StackSamples
from sharpit.engine.collectors.insights.resource_profile.comparison import (
    compare_profiles,
    comparison_limitations,
    pin_baseline_error,
)
from sharpit.engine.collectors.insights.resource_profile.sampler import SHARED, Session, StackSampler
from sharpit.engine.collectors.insights.service import DISABLED
from sharpit.engine.collectors.insights.snapshot import PanelEnabled, hidden_panels
from sharpit.engine.masking import Exposure, Masker

if TYPE_CHECKING:
    import asyncio

    from sharpit.engine.context import SharpitContext

RESOURCES_OFF = (
    "Profile resources joins samples to the request segments the runtime journal's resources source measures: "
    "add resources to SHARPIT_RUNTIME_JOURNAL_SOURCES."
)
DETACHED = "Profile resources needs the capture hooks, which are detached until the application starts again."


class BaselineRefused(Exception):
    """Why a baseline is neither pinned nor cleared: BootUI's ``IllegalStateException``, answered with status 409."""


def _no_loop() -> None:
    return None


def _without_frames(done: dict[str, Any]) -> dict[str, Any]:
    """``done`` for a reader who may not see the names in it, although the session that kept them could."""
    notes = done["limitations"]
    return {
        **done,
        "routes": [{**row, "hotFrames": []} for row in done["routes"]],
        "limitations": notes if report.FRAMES_HIDDEN in notes else [*notes, report.FRAMES_HIDDEN],
    }


def _matches(row: dict[str, Any], needle: str) -> bool:
    """``ResourceProfileService.matchesRoute``: in the route or in one of the frames that a reader sees."""
    texts = [row["route"], *(hot["frame"] for hot in row["hotFrames"][: report.MAX_FRAMES])]
    return any(needle in text.lower() for text in texts)


class ResourceProfile:
    def __init__(
        self,
        journal: Any,
        max_duration: float,
        *,
        context_id: str = "",
        loop: Callable[[], asyncio.AbstractEventLoop | None] = _no_loop,
        masker: Masker | None = None,
        panel_enabled: PanelEnabled | None = None,
        teardowns: list[Callable[[], None]] | None = None,
        sampler: StackSampler = SHARED,
        detached: Callable[[], bool] = lambda: False,
    ) -> None:
        self.journal = journal
        self.max_duration = max_duration
        self.latest: dict[str, Any] | None = None
        self.baseline: dict[str, Any] | None = None
        self.pinned = False
        self._lock = threading.Lock()  # of the three above; no sampler, masking or comparison runs under it
        self._context_id = context_id
        self._loop = loop
        self._masker = masker or Masker(Exposure.MASKED, True)
        self._panel_enabled = panel_enabled
        self._teardowns: list[Callable[[], None]] = [] if teardowns is None else teardowns
        self._sampler = sampler
        self._detached = detached

    def status(self, query: str | None = None) -> dict[str, Any]:
        """The session's state and the last session's results; starts nothing. ``query`` keeps the routes and the rows
        of the comparison that match a route, a hot frame or, for the comparison, a status such as ``grew``."""
        session = self._sampler.session()
        reason = self._unavailable()
        if reason is not None and session.state != sampler.RUNNING:
            return report.dto("UNAVAILABLE", self.max_duration, reason)
        with self._lock:
            latest, baseline, pinned = self.latest, self.baseline, self.pinned
        failed = session.state == sampler.FAILED and session.owner == self._context_id
        if failed or session.state == sampler.RUNNING:
            shown = report.dto(session.state, self.max_duration, session.reason, session)
        elif latest is None:
            shown = report.dto(sampler.IDLE, self.max_duration)
        else:
            shown = self._results(latest, baseline, pinned, query)
        if baseline is not None:
            times = {"baselineStartedAt": baseline["startedAt"], "baselineFinishedAt": baseline["finishedAt"]}
            shown.update(baselinePinned=pinned, **times)
        return shown

    def pin_baseline(self) -> dict[str, Any]:
        """Compare later sessions with the last finished one, until ``clear_baseline``."""
        self._require_available()
        with self._lock:
            latest = self.latest
            refused = pin_baseline_error(latest)
            if refused is None:
                self.baseline, self.pinned = latest, True
        if refused is not None:
            raise BaselineRefused(refused)
        return self.status()

    def clear_baseline(self) -> dict[str, Any]:
        """Forget the baseline, pinned or not."""
        self._require_available()
        with self._lock:
            self.baseline, self.pinned = None, False
        return self.status()

    def start(self) -> dict[str, Any]:
        """Start a session of the configured length, unless one runs or the samples could not be joined."""
        if self._unavailable() is None:
            if self._end not in self._teardowns:  # before the thread: an application that goes takes its session along
                self._teardowns.append(self._end)
            samples = StackSamples(self._context_id, self._loop, frames=self._frames_shown())
            self._sampler.start(self.max_duration, samples, lambda session: self._completed(samples, session))
        return self.status()

    def stop(self) -> dict[str, Any]:
        """End the running session now and return its results."""
        self._sampler.stop()
        return self.status()

    def _end(self) -> None:
        self._sampler.stop(self._context_id)

    def _completed(self, samples: StackSamples, session: Session) -> None:
        """Name each request's route once, when the session completes, before the journal may evict it."""
        routes = self.journal.request_routes(samples.requests.keys())
        notes = [] if self._frames_shown() else [report.FRAMES_HIDDEN]
        if self.journal.sampler is not None:
            notes.append(report.NOT_SELECTED)
        done = report.finished(samples, session, self.max_duration, routes, self._masker.mask_name, notes)
        with self._lock:
            if not self.pinned:
                self.baseline = self.latest
            self.latest = done

    def _results(
        self, latest: dict[str, Any], baseline: dict[str, Any] | None, pinned: bool, query: str | None
    ) -> dict[str, Any]:
        """``latest`` as a reader sees it, compared with ``baseline``. Both are the stored objects: the comparison
        tells a session from its baseline by identity."""
        routes_shown = not hidden_panels("http", self._panel_enabled)
        frames_shown = self._frames_shown()
        report_shown = latest if frames_shown else _without_frames(latest)
        needle = (query or "").strip().lower()
        if needle:
            matching = [row for row in report_shown["routes"] if _matches(row, needle)]
            report_shown = {**report_shown, "routes": matching}
        shown = report.cut(report_shown, routes_shown=routes_shown)
        shown["limitations"] += comparison_limitations(latest, baseline, routes_shown=routes_shown)
        shown["comparison"] = compare_profiles(
            latest, baseline, pinned=pinned, routes_shown=routes_shown, frames_shown=frames_shown, query=query
        )
        return shown

    def _frames_shown(self) -> bool:
        return self._masker.mask_text("") is not None  # None: METADATA_ONLY

    def _require_available(self) -> None:
        reason = self._unavailable()
        if reason is not None:
            raise BaselineRefused(reason)

    def _unavailable(self) -> str | None:
        if self.journal is None:
            return DISABLED
        sources = self.journal.sources  # None: no filter
        if sources is not None and "resources" not in sources:
            return RESOURCES_OFF
        if self._detached():  # its teardowns have run: nothing would end a session with the application
            return DETACHED
        return sampler.unavailable_reason()


def resource_profile(ctx: SharpitContext) -> ResourceProfile:
    def panel_enabled(panel_id: str) -> bool:
        panel = ctx.settings.panels.get(panel_id)
        return panel is None or panel.enabled

    return ctx.lazy(
        "runtime-insights.profile",
        lambda: ResourceProfile(
            ctx.capture.journal,
            ctx.settings.resources_jfr_max_duration,
            context_id=ctx.context_id,
            loop=lambda: ctx.capture.loop,
            masker=ctx.masker,
            panel_enabled=panel_enabled,
            teardowns=ctx.capture.teardowns,
            detached=lambda: ctx.capture.wiring is not None and ctx.capture.wiring.detached,
        ),
    )
