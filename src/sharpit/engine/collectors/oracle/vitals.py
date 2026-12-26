"""The settings and the vital signs of the ``oracle`` panel."""

from __future__ import annotations

from sharpit.engine.collectors.oracle import sql_vitals as sql
from sharpit.engine.collectors.oracle.common import State

_IDS = ("session logical reads", "processes_limit", "schema_invalid_objects", "open_cursors_parameter")


def collect(state: State) -> None:
    """Not read yet: every answer is taken for a zero."""
    for name, statement in vars(sql).items():
        if name.isupper():
            state.conn.sent.append((statement, {}))
    state.statistics_level, state.timed, state.rac_cluster = "", True, not state.multitenant
    for section in state.sections.values():
        section.truncated = True
        section.reason("")
        section.hint = ""
        section.reasons.append("unread")
    for name in _IDS:
        state.vital_signs.append({"id": name, "label": "", "value": "0", "unit": "", "scope": "", "source": ""})
        state.time_model.append({"id": name, "label": "", "value": "0", "unit": "", "scope": "", "source": ""})
        state.settings.append(
            {"name": "", "value": "", "databaseValue": "", "scope": "", "source": "", "modified": None}
        )
    state.settings[0]["modified"] = state.settings[-1]["modified"] = "not read"  # type: ignore[typeddict-item]
