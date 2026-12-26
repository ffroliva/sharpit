"""The order in which the ``oracle`` collectors run, which is not the order in which the report shows the sections."""

from __future__ import annotations

from importlib import import_module

from sharpit.engine.collectors.oracle.common import State

# Each module has ``collect(state) -> None``. ``vitals`` reads the settings before the vital signs: they hold
# STATISTICS_LEVEL, without which no timing can be told from a zero. ``objects`` reads the indexes before the tables.
COLLECTORS = ("vitals", "sessions", "statements", "waits", "objects", "storage")


def collect_all(state: State) -> None:
    """Run every collector, then count what the sections hold. A module that is absent is an error, not an empty
    section."""
    for name in COLLECTORS:
        import_module(f"{__package__}.{name}").collect(state)
    counts = {
        "vital-signs": len(state.vital_signs) + len(state.time_model),
        "sessions": len(state.sessions) + len(state.lock_waits),
        "statements": len(state.statements),
        "waits": min(len(state.wait_events), state.limits.max_waits),
        "tables": len(state.tables),
        "indexes": len(state.indexes),
        "storage": len(state.tablespaces) + len(state.undo_intervals),
        "settings": len(state.settings),
    }
    for key, count in counts.items():
        state.sections[key].row_count = count
