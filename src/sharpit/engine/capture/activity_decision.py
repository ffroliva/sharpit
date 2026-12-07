"""What a Live Activity row is decided from: the value the masked event shows, never the raw one (D-shown).

BootUI decides a journal row from its stored structure (``JournalTextExposure.java:28-29,90-100``). sharpit's masker can
rewrite or withhold any field, so a decision reads every field shown: the ``STRUCTURAL_FIELDS`` through the masker's
per-value number path (``masker.mask(key, value)[0]``, what ``journal._masked`` applies to a plain number), every other
field through masked reduced events, one per distinct value. An id is used only when the shown id equals the raw id.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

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
        return ""

    @property
    def severity(self) -> str:
        return ""


class ShownValues:
    """The shown values of one read: one masked reduced event per distinct ``(source, field, value)``."""

    def __init__(self, mask: MaskEvents, memo: Memo, masker: Masker) -> None:
        self._mask = mask
        self._memo = memo
        self._masker = masker

    def structural(self, field: str, value: object) -> object:
        del field, value
        return None

    def text(self, source: str, field: str, value: object) -> str | None:
        del source, field, value
        return None

    def ident(self, source: str, field: str, value: object) -> str | None:
        del source, field, value
        return None


def decide(event: Mapping[str, object], shown: Shown) -> Decision | None:
    """The decision of ``event`` from what ``shown`` shows; ``None`` for a source the feed does not render."""
    del event, shown
    return Decision(source="")
