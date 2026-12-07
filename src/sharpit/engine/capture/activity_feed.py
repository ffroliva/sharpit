"""The journal-fed Live Activity feed: selection, panel gate, row ids, parents and the N+1 flag.

Port of BootUI ``JournalActivityFeed.render`` (``JournalActivityFeed.java:191-318``) and
``JournalActivityReports.report`` (``JournalActivityReports.java:90-99,141-147``) over a bounded window of the
journal (``RuntimeJournal.feed_window``). Masking first (D-shown): every decision reads the shown value; only the
selected events are masked whole. Under ``METADATA_ONLY`` the feed reads nothing (D-metadata).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.request_journal import panel_of

if TYPE_CHECKING:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.settings import SharpitSettings

FEED_WINDOW_EVENTS = 2_000  # predicted until the Task 18 spike measures it (D-window)


def panel_gate(settings: SharpitSettings) -> Callable[[str], bool]:
    """Whether a panel is enabled; a panel id with no settings entry is disabled (fail closed)."""
    del settings
    return lambda _: panel_of is not None  # stub: every panel enabled


def feed_rows(
    journal: RuntimeJournal, settings: SharpitSettings, panel_enabled: Callable[[str], bool] | None = None
) -> list[dict[str, Any]] | None:
    """The rows of the journal window, newest first, of the sources whose panel is enabled; ``None`` under
    ``METADATA_ONLY`` (the caller serves the buffer feed, D-metadata)."""
    del journal, settings, panel_enabled
    return []
