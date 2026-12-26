"""The order in which the ``oracle`` collectors run, which is not the order in which the report shows the sections."""

from __future__ import annotations

from importlib import import_module

from sharpit.engine.collectors.oracle.common import State

# Each module has ``collect(state) -> None``. ``vitals`` reads the settings before the vital signs: they hold
# STATISTICS_LEVEL, without which no timing can be told from a zero. ``objects`` reads the indexes before the tables.
COLLECTORS = ("vitals", "sessions", "statements", "waits", "objects", "storage")


def collect_all(state: State) -> None:
    for name in reversed(COLLECTORS[1:]):
        import_module(f"{__package__}.{name}").collect(state) if name != "storage" else None
