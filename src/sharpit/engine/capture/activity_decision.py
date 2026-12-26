"""What a Live Activity row is decided from: the value the masked event shows, never the raw one (D-shown).

BootUI decides a journal row from its stored structure (``JournalTextExposure.java:28-29,90-100``). sharpit's masker can
rewrite or withhold any field, so a decision reads every field shown: the ``STRUCTURAL_FIELDS`` through the masker's
per-value number path (``masker.mask(key, value)[0]``, what ``journal._masked`` applies to a plain number), every other
field through masked reduced events, one per distinct value. An id is used only when the shown id equals the raw id.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

from sharpit.engine.capture.request_journal.timeline import LENGTH_LIMITS
from sharpit.engine.masking import Masker

STRUCTURAL_FIELDS: frozenset[str] = frozenset(
    {
        "source",
        "status",
        "durationNanos",
        "completedNanos",
        "epochMillis",
        "startedAt",
        "failed",
        "executed",
        "sent",
        "lengthLimited",
    }
)

Memo = dict[tuple[str, str | None], object]


class MaskEvents(Protocol):
    """``RuntimeJournal.masked_events``: the masked copy of ``events`` of ``source``, one memo shared by a read."""

    def __call__(
        self, source: str, events: Iterable[dict[str, object]], memo: Memo | None = None
    ) -> tuple[dict[str, object], ...]: ...


class Shown(Protocol):
    """The shown value of a field of one event: what ``decide`` reads instead of the raw value."""

    def structural(self, field: str, value: object) -> object: ...

    def text(self, source: str, field: str, value: object) -> str | None: ...

    def ident(self, source: str, field: str, value: object) -> str | None: ...


@dataclass(frozen=True, slots=True)
class Decision:
    """What a row's type, severity, time, duration and joins are decided from: shown values only."""

    source: str
    status: int | None = None
    epoch_millis: int | None = None
    duration_nanos: int | None = None
    completed_nanos: int | None = None
    failed: bool = False
    executed: bool = True
    sampled: bool = True  # False: a request kept only for how it, or work of it, ended
    sent: bool = True
    length_limited: bool = False
    level: str | None = None
    provenance: str | None = None
    finish_reason: str | None = None
    group_id: str | None = None
    request_id: str | None = None
    trace_id: str | None = None
    execution_id: str | None = None

    @property
    def type(self) -> str:
        return _TYPES[self.source]

    @property
    def severity(self) -> str:
        return _SEVERITY[self.source](self)


def _request_severity(decision: Decision) -> str:
    status = decision.status or 0  # JournalActivityFeed.requestSeverity; SLOW comes with the threshold (Task 8)
    if status >= 500:
        return "ERROR"
    if status >= 400:
        return "WARN"
    return "OK"


def _sql_severity(decision: Decision) -> str:
    return "ERROR" if decision.failed else "OK"


def _log_severity(decision: Decision) -> str:
    return "ERROR" if (decision.level or "").upper() == "ERROR" else "WARN"


def _mail_severity(decision: Decision) -> str:
    return "OK" if decision.sent else "WARN"


def _ai_severity(decision: Decision) -> str:
    if decision.failed:
        return "ERROR"
    if decision.length_limited:
        return "WARN"
    return "OK"


_TYPES: Mapping[str, str] = {
    "http": "REQUEST",
    "sql": "SQL",
    "exception": "EXCEPTION",
    "log": "LOG",
    "mail": "MAIL",
    "ai": "AI",
}
_SEVERITY: Mapping[str, Callable[[Decision], str]] = {
    "http": _request_severity,
    "sql": _sql_severity,
    "exception": lambda _: "ERROR",
    "log": _log_severity,
    "mail": _mail_severity,
    "ai": _ai_severity,
}
_TEXT_FIELDS: Mapping[str, tuple[str, ...]] = {
    "sql": ("provenance",),
    "exception": ("groupId",),
    "log": ("level",),
    "ai": ("finishReason",),
}
_ID_FIELDS = ("requestId", "traceId", "executionId")


def duration_ms(decision: Decision) -> int | None:
    """``JournalActivityFeed.millis``: the shown duration in milliseconds, ``None`` when absent or negative."""
    nanos = decision.duration_nanos
    return None if nanos is None or nanos < 0 else nanos // 1_000_000


class ShownValues:
    """The shown values of one read: one masked reduced event per distinct ``(source, field, value)``."""

    def __init__(self, mask: MaskEvents, memo: Memo, masker: Masker) -> None:
        self._mask = mask
        self._memo = memo
        self._masker = masker
        self._seen: dict[tuple[str, str, str], str | None] = {}
        self._together: dict[tuple[str, tuple[tuple[str, str], ...]], Mapping[str, object]] = {}

    def seed(self, source: str, raw: Mapping[str, object], shown: Mapping[str, object]) -> None:
        """Record the shown text of each text field of an event already masked whole (D-q), so ``text`` masks no
        reduced event for it."""
        for field, value in raw.items():
            if isinstance(value, str):
                seen = shown.get(field)
                self._seen.setdefault((source, field, value), seen if isinstance(seen, str) else None)

    def fields(self, source: str, values: Mapping[str, str]) -> Mapping[str, object]:
        """The shown ``values``, masked together in one reduced event once per read (a route label's parts)."""
        key = (source, tuple(sorted(values.items())))
        if key not in self._together:
            masked = self._mask(source, (dict(values),), memo=self._memo)
            self._together[key] = masked[0] if masked else {}
        return self._together[key]

    def structural(self, field: str, value: object) -> object:
        """The value through the per-value number path; withheld or masked (another value) reads as absent."""
        shown = self._masker.mask(field, value)[0]
        return shown if type(shown) is type(value) and shown == value else None

    def text(self, source: str, field: str, value: object) -> str | None:
        """The shown text of ``value``, masked alone in a reduced event once per read; a non-text value is absent."""
        if not isinstance(value, str):
            return None
        key = (source, field, value)
        if key not in self._seen:
            masked = self._mask(source, ({field: value},), memo=self._memo)
            shown = masked[0].get(field) if masked else None
            self._seen[key] = shown if isinstance(shown, str) else None
        return self._seen[key]

    def ident(self, source: str, field: str, value: object) -> str | None:
        """An id, only when it is non-blank and shown as it was recorded: a withheld or masked id is absent."""
        if not isinstance(value, str) or not value.strip():
            return None
        return value if self.text(source, field, value) == value else None


def decide(event: Mapping[str, object], shown: Shown) -> Decision | None:
    """The decision of ``event`` from what ``shown`` shows; ``None`` for a source the feed does not render."""
    source = shown.structural("source", event.get("source"))
    if not isinstance(source, str) or source not in _TYPES:
        return None

    def number(field: str) -> int | None:
        value = shown.structural(field, event.get(field))
        return value if type(value) is int else None

    def flag(field: str) -> bool | None:
        value = shown.structural(field, event.get(field))
        return value if type(value) is bool else None

    texts = {field: shown.text(source, field, event.get(field)) for field in _TEXT_FIELDS.get(source, ())}
    request_id, trace_id, execution_id = (shown.ident(source, field, event.get(field)) for field in _ID_FIELDS)
    provenance, finish = texts.get("provenance"), texts.get("finishReason")
    epoch = number("epochMillis")
    return Decision(
        source=source,
        status=number("status"),
        epoch_millis=number("startedAt") if epoch is None else epoch,
        duration_nanos=number("durationNanos"),
        completed_nanos=number("completedNanos"),
        failed=flag("failed") is True,
        executed=flag("executed") is not False and provenance in (None, "EXECUTION"),  # is_sql_executed, shown
        sampled=flag("childrenSampled") is not False,
        sent=flag("sent") is not False,  # an absent sent means sent, as the timeline reads it
        length_limited=flag("lengthLimited") is True or (finish is not None and finish.lower() in LENGTH_LIMITS),
        level=texts.get("level"),
        provenance=provenance,
        finish_reason=finish,
        group_id=texts.get("groupId"),
        request_id=request_id,
        trace_id=trace_id,
        execution_id=execution_id,
    )
