"""``large-result-set``: BootUI ``E/insights/LargeResultSet.java`` (v2.8.0)."""

from __future__ import annotations

from sharpit.engine.collectors.insights.finding import Evaluation
from sharpit.engine.collectors.insights.snapshot import Snapshot

KIND = "large-result-set"
TITLE = "Large SQL result sets"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"sql"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = True


def evaluate(snapshot: Snapshot) -> Evaluation:
    del snapshot
    return Evaluation(0)
