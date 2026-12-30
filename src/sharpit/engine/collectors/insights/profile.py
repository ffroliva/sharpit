"""Profile resources (BootUI ``ResourceProfileService``): a session starts only when it is asked for, and its samples
are reported by route. Reading the status starts nothing.

The per-route rows are HTTP Exchanges evidence: while that panel is off each read keeps the session's totals and
withholds the rows, saying why. The last two finished reports are kept whole, in ``latest`` and ``previous``:
``resource_profile.comparison.compare_profiles(latest, previous)`` is the comparison, which the report leaves null.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sharpit.engine.collectors.insights.resource_profile import report, sampler
from sharpit.engine.collectors.insights.resource_profile.attribution import StackSamples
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


def _no_loop() -> None:
    return None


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
    ) -> None:
        self.journal = journal
        self.max_duration = max_duration
        self.latest: dict[str, Any] | None = None
        self.previous: dict[str, Any] | None = None
        self._context_id = context_id
        self._loop = loop
        self._masker = masker or Masker(Exposure.MASKED, True)
        self._frames_shown = self._masker.mask_text("") is not None  # None: METADATA_ONLY
        self._panel_enabled = panel_enabled
        self._teardowns: list[Callable[[], None]] = [] if teardowns is None else teardowns
        self._sampler = sampler

    def status(self) -> dict[str, Any]:
        """The session's state and the last session's results; starts nothing."""
        session = self._sampler.session()
        reason = self._unavailable()
        if reason is not None and session.state != sampler.RUNNING:
            return report.dto("UNAVAILABLE", self.max_duration, reason)
        failed = session.state == sampler.FAILED and session.owner == self._context_id
        if failed or session.state == sampler.RUNNING:
            return report.dto(session.state, self.max_duration, session.reason, session)
        if self.latest is None:
            return report.dto(sampler.IDLE, self.max_duration)
        return report.cut(self.latest, routes_shown=not hidden_panels("http", self._panel_enabled))

    def start(self) -> dict[str, Any]:
        """Start a session of the configured length, unless one runs or the samples could not be joined."""
        if self._unavailable() is None:
            if self._end not in self._teardowns:  # before the thread: an application that goes takes its session along
                self._teardowns.append(self._end)
            samples = StackSamples(self._context_id, self._loop, frames=self._frames_shown)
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
        notes = [] if self._frames_shown else [report.FRAMES_HIDDEN]
        if self.journal.sampler is not None:
            notes.append(report.NOT_SELECTED)
        done = report.finished(samples, session, self.max_duration, routes, self._masker.mask_name, notes)
        self.latest, self.previous = done, self.latest

    def _unavailable(self) -> str | None:
        if self.journal is None:
            return DISABLED
        sources = self.journal.sources  # None: no filter
        if sources is not None and "resources" not in sources:
            return RESOURCES_OFF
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
        ),
    )
