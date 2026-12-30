"""The settings and the vital signs of the ``oracle`` panel."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NamedTuple

from sharpit.engine.collectors.oracle import sql_vitals as sql
from sharpit.engine.collectors.oracle.common import CONTAINER, INSTANCE, SCHEMA, SESSION, State, grant_hint, metric
from sharpit.engine.collectors.oracle.queries import Row
from sharpit.engine.collectors.oracle.values import counter, limit_or_counter, setting_value
from sharpit.engine.masking import MASK

_LEVELS = ("BASIC", "TYPICAL", "ALL")
_PARAMETERS = "SYS.V_$PARAMETER"
_NLS = "SYS.NLS_SESSION_PARAMETERS"
# With these values, or without the parameter, SYSDATE tells the time of the views' own dates.
_CLOCK = {
    "time_at_dbtimezone": {"OFF"},
    "fixed_date": {"", "NONE"},
    "sysdate_at_dbtimezone": {"FALSE"},
}
_BASIC = "STATISTICS_LEVEL is BASIC; DB time-model and segment timing statistics are disabled."
_NOT_TIMED = "TIMED_STATISTICS is FALSE; the server does not measure times, so they are unknown."
_BLOCKS = {"session logical reads", "physical reads", "db block changes", "consistent gets", "db block gets"}


def collect(state: State) -> None:
    # The settings come first: without STATISTICS_LEVEL a time that was not measured looks like a time of zero.
    denied, unread = _parameters(state)
    nls_denied, nls_unread = _nls(state)
    if unread and nls_unread:
        section = state.sections["settings"]
        section.skipped = denied or nls_denied
        section.failed = not section.skipped
    if not state.is_lost("vital-signs"):
        _vital_signs(state)


def _parameters(state: State) -> tuple[bool, bool]:
    """Read the server parameters; returns whether they were denied and whether they are missing."""
    section = state.sections["settings"]
    outcome = state.query("settings", _PARAMETERS, sql.PARAMETERS, {}, state.limits.max_settings, INSTANCE)
    if outcome.denied:
        section.reason(f"{_PARAMETERS} is inaccessible; showing session and database NLS settings only.")
        section.suggest(grant_hint(_PARAMETERS))
    elif outcome.rows is None:
        section.reason(outcome.reason)
    raw: dict[str, str] = {}
    for row in outcome.rows.values if outcome.rows else ():
        name, value, modified = state.text(row["name"]), row["value"], row["ismodified"]
        raw[(name or "").lower()] = str(value or "").strip().upper()
        if (name or "").lower() in _CLOCK:
            continue  # read for the ages of the transactions; BootUI does not report it
        state.settings.append(
            {
                "name": name,
                "value": setting_value(name or "", value, state.masker, state.exposure),
                "databaseValue": None,
                "scope": SESSION,
                "source": _PARAMETERS,
                "modified": None if modified is None else str(modified).strip().upper() != "FALSE",
            }
        )
    _statistics(state, raw)
    if outcome.rows is not None and not outcome.rows.truncated and outcome.rows.reason is None:
        state.one_clock = all(raw[name] in usual for name, usual in _CLOCK.items() if name in raw)
    return outcome.denied, outcome.rows is None


def _statistics(state: State, raw: dict[str, str]) -> None:
    state.open_cursors_limit = counter(raw.get("open_cursors"))
    if raw.get("statistics_level") in _LEVELS:
        state.statistics_level = raw["statistics_level"]
        state.timed = state.statistics_level != "BASIC"
    if raw.get("timed_statistics") == "FALSE":
        state.timed = False


def _nls(state: State) -> tuple[bool, bool]:
    section = state.sections["settings"]
    remaining = state.limits.max_settings - len(state.settings)
    if remaining <= 0:
        if section.truncated:
            return False, False
        outcome = state.query("settings", _NLS, sql.NLS_PARAMETERS, {}, 0, SESSION)
        if outcome.rows is None:
            section.reason(outcome.reason)
        return outcome.denied, outcome.rows is None
    outcome = state.query("settings", _NLS, sql.NLS_PARAMETERS, {}, remaining, SESSION)
    if outcome.rows is None:
        section.reason(outcome.reason)
    for row in outcome.rows.values if outcome.rows else ():
        name = state.text(row["name"])
        session, database = (
            setting_value(name or "", row[column], state.masker, state.exposure)
            for column in ("session_value", "database_value")
        )
        hidden = session is None or database is None or MASK in session or MASK in database
        state.settings.append(
            {
                "name": name,
                "value": session,
                "databaseValue": database,
                "scope": SESSION,
                "source": _NLS,
                "modified": None if hidden else session != database,  # two hidden values look the same
            }
        )
    return outcome.denied, outcome.rows is None


@dataclass
class _Views:
    """The server's views of the vital signs, and which of them the account may not read."""

    state: State
    denied: list[str] = field(default_factory=lambda: [])
    read: bool = False

    def rows(self, source: str, statement: str, cap: int, scope: str) -> list[Row]:
        outcome = self.state.query("vital-signs", source, statement, {}, cap, scope)
        if outcome.rows is not None:
            self.read = True
            return outcome.rows.values
        if outcome.denied:
            self.denied.append(source)
        else:
            self.state.sections["vital-signs"].reason(outcome.reason)
        return []


class _Counters(NamedTuple):
    """A view with one counter in each row."""

    source: str
    statement: str
    cap: int
    scope: str
    column: str
    prefix: str
    label: str
    unit: Callable[[str, Row], str]


def _stat_unit(name: str, _row: Row) -> str:
    if name == "redo size":
        return "bytes"
    if name in _BLOCKS:
        return "blocks"
    return "count"


def _sga_unit(_name: str, _row: Row) -> str:
    return "bytes"


def _pga_unit(_name: str, row: Row) -> str:
    return {"bytes": "bytes", "percent": "%"}.get(str(row["unit"]).lower(), "count")


_SYSSTAT = {
    True: _Counters("SYS.V_$CON_SYSSTAT", sql.SYSSTAT_CONTAINER, 30, CONTAINER, "value", "", "", _stat_unit),
    False: _Counters("SYS.V_$SYSSTAT", sql.SYSSTAT_INSTANCE, 30, INSTANCE, "value", "", "", _stat_unit),
}
_MEMORY = (
    _Counters("SYS.V_$SGAINFO", sql.SGA_INFO, 20, INSTANCE, "bytes", "sga:", "SGA ", _sga_unit),
    _Counters("SYS.V_$PGASTAT", sql.PGA_STAT, 20, INSTANCE, "value", "pga:", "PGA ", _pga_unit),
)


def _vital_signs(state: State) -> None:
    views = _Views(state)
    _instance(views)
    if state.multitenant:
        _container(views)
    _resource_limits(views)
    _time_model(views)
    for view in (_SYSSTAT[state.multitenant], *_MEMORY):
        _counters(views, view)
    _invalid_objects(state)
    if state.open_cursors_limit is not None:
        limit = state.open_cursors_limit
        _add(state, "open_cursors_parameter", "open_cursors (per session limit)", limit, "count", SESSION, _PARAMETERS)
    _conclude(views)


def _conclude(views: _Views) -> None:
    state, denied = views.state, views.denied
    section = state.sections["vital-signs"]
    if denied:
        section.reason(
            f"Server-wide vital signs are incomplete because {', '.join(denied)} {'is' if len(denied) == 1 else 'are'} "
            "inaccessible; schema-scoped indicators remain visible."
        )
        section.suggest(grant_hint(*denied))
    if not views.read and not state.vital_signs:
        section.skipped = bool(denied)
        section.failed = not section.skipped


def _add(state: State, key: str, label: str, value: str | None, unit: str, scope: str, source: str) -> None:
    """Add a vital sign. The first row of a name counts: it is that of the whole instance."""
    if all(known["id"] != key for known in state.vital_signs):
        state.vital_signs.append(metric(key, label, value, unit, scope, source))


def _instance(views: _Views) -> None:
    state = views.state
    for row in views.rows("SYS.V_$INSTANCE", sql.INSTANCE_INFO, 1, INSTANCE):
        state.instance_number = state.text(row["instance_number"]) or state.instance_number
        state.instance_name = state.text(row["instance_name"]) or state.instance_name
        state.startup_time = state.text(row["startup_time_iso"])
        state.rac_cluster = None if row["parallel"] is None else str(row["parallel"]).upper() == "YES"


def _container(views: _Views) -> None:
    source = "SYS.V_$CONTAINERS"
    for row in views.rows(source, sql.CONTAINER_INFO, 1, CONTAINER):
        views.state.container_open_time = views.state.text(row["open_time_iso"])
        if (size := counter(row["total_size"])) is not None:
            _add(views.state, "container_total_bytes", "Container size", size, "bytes", CONTAINER, source)


def _resource_limits(views: _Views) -> None:
    state, source = views.state, "SYS.V_$RESOURCE_LIMIT"
    for row in views.rows(source, sql.RESOURCE_LIMITS, 10, INSTANCE):
        if name := state.text(row["resource_name"]):
            label = name[:1].upper() + name[1:]
            used, limit = counter(row["current_utilization"]), limit_or_counter(row["limit_value"])
            _add(state, f"{name}_current", f"{label} (current)", used, "count", INSTANCE, source)
            _add(state, f"{name}_limit", f"{label} (limit)", limit, "count", INSTANCE, source)


def _time_model(views: _Views) -> None:
    state = views.state
    section = state.sections["vital-signs"]
    if state.statistics_level == "BASIC":
        section.reason(_BASIC)
        return
    if state.timed is False:
        section.reason(_NOT_TIMED)
    source, statement, scope = (
        ("SYS.V_$CON_SYS_TIME_MODEL", sql.TIME_MODEL_CONTAINER, CONTAINER)
        if state.multitenant
        else ("SYS.V_$SYS_TIME_MODEL", sql.TIME_MODEL_INSTANCE, INSTANCE)
    )
    for row in views.rows(source, statement, 16, scope):
        if name := state.text(row["stat_name"]):
            state.time_model.append(metric(name, name, state.micros(row["value"]), "us", scope, source))


def _counters(views: _Views, view: _Counters) -> None:
    for row in views.rows(view.source, view.statement, view.cap, view.scope):
        if name := views.state.text(row["name"]):
            value, unit = counter(row[view.column]), view.unit(name, row)
            _add(views.state, view.prefix + name, view.label + name, value, unit, view.scope, view.source)


def _invalid_objects(state: State) -> None:
    source = "SYS.ALL_OBJECTS"
    if state.current_schema is None:
        return
    binds = {"schema": state.current_schema}
    rows = state.rows("vital-signs", source, sql.SCHEMA_INVALID_OBJECTS, binds, 1, SCHEMA)
    for row in rows.values if rows else ():
        count = counter(row["invalid_count"])
        _add(state, "schema_invalid_objects", "Invalid schema objects", count, "count", SCHEMA, source)
