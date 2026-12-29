"""The sensor lane: which of the process and file sensors a context runs, and how it switches them (W6 lane S3).

Built at install only when ``agent_sensors`` names a sensor this version ships (``processes``, ``files``); with none, no
lane exists and the audit hook is never installed. Each sensor is also a capture-registry entry, so suspending the
registry (idle, low-footprint) switches the sensor off at the hook; detaching (shutdown, ``uninstall_capture``)
unbinds it, leaving the resident hook inert.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.journal import JournalSink, RuntimeJournal
from sharpit.engine.sensors.audit import AuditHub, Sensor, hub, row_size
from sharpit.engine.sensors.files import FilesSensor
from sharpit.engine.sensors.floor import DEFAULT_REASONS, SWITCHABLE_SENSORS
from sharpit.engine.sensors.gaps import Gaps
from sharpit.engine.sensors.processes import ProcessesSensor
from sharpit.engine.sensors.rows import RINGED, HandOver, SensorRows, TeeSink
from sharpit.engine.sensors.sinks import SecuritySinksSensor, SinkMatcher
from sharpit.engine.sensors.sinks.checks import CheckGroup, GroupStatus, SecurityChecks
from sharpit.engine.sensors.sinks.clients import CLIENTS, ClientSink
from sharpit.engine.sensors.sinks.drivers import DRIVERS, DriverGroup
from sharpit.engine.sensors.sinks.text import TemplateSink

if TYPE_CHECKING:
    from sharpit.engine.masking import Masker

BUILT = RINGED  # the sensors this version builds
SWITCHABLE = tuple(name for name in SWITCHABLE_SENSORS if name in BUILT)  # BootUI keeps processes always on


def _wipe(sensor: Sensor | None) -> None:
    wipe = getattr(sensor, "wipe", None)
    if callable(wipe):
        wipe()


class SensorHook:
    """One sensor as a capture-registry entry (``Suspendable``)."""

    def __init__(self, name: str, lane: SensorLane) -> None:
        self.name = name
        self._lane = lane

    def suspend(self) -> None:
        self._lane.pause(self.name)

    def resume(self) -> None:
        self._lane.unpause(self.name)

    def discard(self) -> None:
        """Suspension never clears recorded rows; only an explicit recording clear does."""


class SensorLane:
    def __init__(
        self,
        sensors: list[Sensor],
        sink: JournalSink,
        audit: AuditHub = hub,
        configured: tuple[str, ...] | None = None,
        rows: SensorRows | None = None,
        on_matcher: Callable[[SinkMatcher | None], None] | None = None,
        checks: SecurityChecks | None = None,
    ) -> None:
        self._sensors = {sensor.name: sensor for sensor in sensors}
        self._configured = frozenset(self._sensors if configured is None else configured)
        self._sink = sink
        self._hub = audit
        self._paused: set[str] = set()
        # off by the action or by configuration (a switchable sensor nobody asked for starts off): kept across restarts
        self._switched_off = {name for name in self._sensors if name in SWITCHABLE and name not in self._configured}
        self._matcher: SinkMatcher | None = getattr(self._sensors.get("security-sinks"), "matcher", None)
        self._on_matcher = on_matcher
        self._checks = checks
        self.attached = False
        self.gaps = Gaps() if self._matcher is None else self._matcher.gaps  # the ledger of the session
        self.sources: Callable[[], Iterable[str]] = tuple  # the reasons for which SQL is not recorded at this moment
        self._sinks_wanted: bool | None = None  # None until the lane is attached
        self._on: frozenset[str] = frozenset()
        self._was_on: frozenset[str] = frozenset()
        self._off_now: frozenset[str] = frozenset()  # per request: read once, never computed
        self._missed: frozenset[str] = frozenset()  # sensors off while a request ran, that have not been on yet
        self.sinks_interrupted = False  # an "interrupted" of the ledger was the sinks sensor: its counts lack a part
        self.rows = rows or SensorRows()
        self._sync_sinks()

    def _sync_sinks(self) -> None:
        """The sensor's two halves: request-value matching only where it was built, the checks always."""
        on = self.is_on("security-sinks")
        wanted = "security-sinks" not in self._paused | self._switched_off
        if self.attached or self._sinks_wanted is not None:
            if self._sinks_wanted not in (None, wanted):  # BootUI counts it without a request
                self.gaps["interrupted"] += 1
                self.sinks_interrupted = True
            self._sinks_wanted = wanted
        now = frozenset(name for name in self._sensors if self.is_on(name))
        off, self._on, self._was_on = self._on - now, now, self._was_on | now
        self._off_now = frozenset(self._sensors) - now
        self._miss(off if self.gaps.running else frozenset())
        if self._checks is not None:
            self._checks.switch(on)
        if self._matcher is not None:
            self._matcher.enabled = on
            if self._on_matcher is not None:
                self._on_matcher(self._matcher if on else None)

    def _miss(self, names: frozenset[str]) -> None:
        """A request ran while the sensors ``names`` were off: a gap for one that is on at another time of the session.
        A lane detached and attached again with no request in between (an application started twice) missed nothing."""
        self._missed |= names
        if missed := self._missed & self._was_on:
            self.gaps["interrupted"] += 1
            self.sinks_interrupted |= "security-sinks" in missed
            self._missed -= self._was_on

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._sensors)

    def is_on(self, name: str) -> bool:
        return self.attached and name in self._sensors and name not in self._paused and name not in self._switched_off

    def holder_status(self) -> Counter[str] | None:
        """What was compared and the ledger; None while the setting is off (the lane then has no matcher)."""
        return None if self._matcher is None else self._matcher.holder_status()

    def not_recorded(self) -> list[str]:
        """The reasons that hold at this moment and are in the ledger only once ``keep_sources`` has run."""
        return [*self.sources(), *(() if self._checks is None else self._checks.replaced)]

    def keep_sources(self) -> None:
        """Before the SQL sources are detached or suspended: what holds until now stays a gap."""
        if self.attached:
            for name in self.not_recorded():
                self.gaps[name] += 1

    def check_groups(self) -> dict[str, GroupStatus]:
        return {} if self._checks is None else self._checks.groups

    def text_sinks(self) -> tuple[GroupStatus, ...]:
        """The watched request-value sinks; none while the setting is off."""
        return () if self._checks is None else self._checks.text_sinks

    def request_started(self) -> None:
        """At the start of a host request, never of a console read."""
        if self._checks is not None:
            self._checks.request_started()
        self.gaps.running += 1
        if self._off_now:
            self._miss(self._off_now)

    def request_missed(self) -> None:
        """A host request ran while the capture of this application was detached or suspended."""
        self._miss(frozenset(self._sensors))

    def hooks(self) -> list[SensorHook]:
        return [SensorHook(name, self) for name in self._sensors]

    def attach(self) -> None:
        """Bind every sensor that is neither paused nor switched off; idempotent."""
        self.attached = True
        for name, sensor in self._sensors.items():
            # a sensor without events needs no audit hook
            if sensor.events and name not in self._paused | self._switched_off and not self._hub.is_on(sensor):
                self._hub.enable(sensor, self._sink, self.gaps)
        self._sync_sinks()

    def detach(self) -> None:
        self.attached = False
        self._sync_sinks()
        self.gaps.running = 0
        for sensor in self._sensors.values():
            self._hub.release(sensor)
            _wipe(sensor)

    def pause(self, name: str) -> None:
        self._set(self._paused, name, True)

    def unpause(self, name: str) -> None:
        self._set(self._paused, name, False)

    def _set(self, off: set[str], name: str, value: bool) -> None:
        (off.add if value else off.discard)(name)
        if not value and self.attached:
            self.attach()
            return
        self._sync_sinks()
        if value and (sensor := self._sensors.get(name)) is not None:
            self._hub.disable(sensor)
            _wipe(sensor)

    def request_ended(self, request_id: str) -> None:
        if self._matcher is not None:
            self._matcher.request_ended(request_id)
        if self._checks is not None:
            self._checks.request_ended()
        self.gaps.running = max(0, self.gaps.running - 1)

    def toggles(self) -> list[dict[str, Any]]:
        """``JavaAgentSensorToggleDto`` for each sensor this lane switches at run time."""
        return [
            {
                "id": name,
                "configured": name in self._configured,
                "enabled": (on := name not in self._switched_off),
                "overridden": on != (name in self._configured),
                "state": "installed" if on else "off",
                "optInReason": DEFAULT_REASONS[name],
                "available": True,
                "unavailableReason": None,
                "failure": None,
            }
            for name in self._sensors
            if name in SWITCHABLE
        ]

    def switch(self, name: str, enabled: bool) -> bool:
        """The W6 sensor action: False when this lane cannot switch ``name`` (not configured or not switchable)."""
        if name not in self._sensors or name not in SWITCHABLE:
            return False
        self._set(self._switched_off, name, not enabled)
        return True


def build_lane(
    configured: tuple[str, ...],
    sink: JournalSink | None,
    mask_path: Callable[[str], str],
    own: tuple[str, ...] = (),
    audit: AuditHub = hub,
    *,
    request_values: bool = False,
    context_id: str = "",
    owner: Callable[[Mapping[str, Any]], str | None] = lambda scope: None,
    masker: Masker | None = None,
    on_matcher: Callable[[SinkMatcher | None], None] | None = None,
) -> SensorLane | None:
    """The lane for ``configured`` sensors, or None: nothing configured, or no journal to offer to."""
    if not any(name in configured for name in BUILT) or sink is None:
        return None
    rows = SensorRows()
    tee = TeeSink(sink, rows)

    def _publish_sink_row(row: Mapping[str, Any]) -> None:
        started = 0 if row.get("requestId") is None else int(row["at"])
        tee.offer_flat(dict(row), row_size(row), started)

    hand_over = HandOver(tee, rows)
    rows.before_read = hand_over.flush
    if isinstance(sink, RuntimeJournal):
        sink.before_read = hand_over.flush
    matcher = (
        SinkMatcher(
            context_id,
            on=False,
            owner=owner,
            masker=masker,
            publish=_publish_sink_row,
            hand_over=hand_over.put,
        )
        if request_values
        else None
    )
    text_sinks: tuple[CheckGroup, ...] = ()
    drivers: tuple[DriverGroup, ...] = ()
    if matcher is not None:
        drivers = tuple(DriverGroup(spec, context_id, hand_over, matcher.gaps) for spec in DRIVERS)
        text_sinks = TemplateSink(matcher, hand_over), *(ClientSink(spec, matcher, hand_over) for spec in CLIENTS)
    checks = SecurityChecks(context_id, hand_over, text_sinks=text_sinks, drivers=drivers)
    built: dict[str, Any] = {
        "processes": lambda: ProcessesSensor(matcher=matcher, context_id=context_id),
        "files": lambda: FilesSensor(mask_path, own=own, matcher=matcher, context_id=context_id),
        "security-sinks": lambda: checks if matcher is None else SecuritySinksSensor(matcher),
    }
    # a switchable sensor is built even when not configured, off: the action may switch it on (BootUI's toggle)
    wanted = [name for name in BUILT if name in configured or name in SWITCHABLE]
    return SensorLane([built[name]() for name in wanted], tee, audit, configured, rows, on_matcher, checks)
