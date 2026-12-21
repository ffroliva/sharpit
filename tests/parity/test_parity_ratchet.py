"""Ratchet: pinned counts a lane raises when it closes a row.

Lowering a pin needs its reason in the PR body (no direction check is possible without history).
"""

from __future__ import annotations

import json
from pathlib import Path

PARITY = Path(__file__).parent
ROUTES_MATCHED_PIN = 5
# 83 = 106 less 22 matched rows BootUI 2.8.0 removed (copilot, claude-code and github panel properties) and the
# vulnerabilities.epss-enabled row, which 2.8.0 makes a tri-state and which moves to partial until the dependency
# provider lane ports it.
PROPERTIES_MATCHED_PIN = 84


def test_matched_routes_ratchet() -> None:
    """Pinned count a lane raises when it closes a row; lowering a pin needs its reason in the PR body."""
    counts = json.loads((PARITY / "routes_status.json").read_text("utf-8"))["counts"]
    assert counts["matched"] == ROUTES_MATCHED_PIN


def test_matched_properties_ratchet() -> None:
    """Pinned count a lane raises when it closes a row; lowering a pin needs its reason in the PR body."""
    rows = json.loads((PARITY / "properties_status.json").read_text("utf-8"))["properties"]
    assert sum(row["status"] == "matched" for row in rows) == PROPERTIES_MATCHED_PIN
