"""Ratchet: pinned counts a lane raises when it closes a row.

Lowering a pin needs its reason in the PR body (no direction check is possible without history).
"""

from __future__ import annotations

import json
from pathlib import Path

PARITY = Path(__file__).parent
ROUTES_MATCHED_PIN = 5
# 84 = 106 less 22 matched rows BootUI 2.8.0 removed (copilot, claude-code and github panel properties). 87 adds
# advisors.require-dismissal-note, vulnerabilities.enabled and vulnerabilities.provider. 94 adds
# the six vulnerabilities.dependency-track properties that read a project. 97 adds the address and the login of
# vulnerabilities.nexus-iq, 99 its application and stage. 103 adds the four of vulnerabilities.snyk. 106 adds the
# three numeric runtime-journal.sampling properties (enabled stays adapted because sharpit defaults it to false).
# 108 adds the two of vulnerabilities.dependency-track that upload. 116 adds the eight row limits of oracle.
PROPERTIES_MATCHED_PIN = 116


def test_matched_routes_ratchet() -> None:
    """Pinned count a lane raises when it closes a row; lowering a pin needs its reason in the PR body."""
    counts = json.loads((PARITY / "routes_status.json").read_text("utf-8"))["counts"]
    assert counts["matched"] == ROUTES_MATCHED_PIN


def test_matched_properties_ratchet() -> None:
    """Pinned count a lane raises when it closes a row; lowering a pin needs its reason in the PR body."""
    rows = json.loads((PARITY / "properties_status.json").read_text("utf-8"))["properties"]
    assert sum(row["status"] == "matched" for row in rows) == PROPERTIES_MATCHED_PIN
