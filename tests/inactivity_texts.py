"""The fixed inactivity log texts (BootUI 2.6.0), written out once for the engine and FastAPI tests."""

from __future__ import annotations

AUTO_TEXT = (
    "sharpit is inactive in AUTO mode: no enabled profile is active and no reloading development server was detected."
    " For local development, activate a SHARPIT_ENABLED_PROFILES profile or set SHARPIT_ENABLED=ON."
)
OFF_TEXT = "sharpit is inactive: SHARPIT_ENABLED=OFF."
DISABLED_PROFILE_TEXT = "sharpit is inactive: an active profile matches SHARPIT_DISABLED_PROFILES."
INVALID_TEXT = "sharpit is inactive: invalid SHARPIT_ENABLED configuration (fail-closed). Use AUTO, ON, or OFF."
