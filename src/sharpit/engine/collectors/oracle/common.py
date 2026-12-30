"""What the ``oracle`` collectors share: one read's state, its sections, and the data source it becomes."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sharpit.engine.collectors.oracle import queries
from sharpit.engine.collectors.oracle.dto import (
    Capability,
    DataSource,
    Diagnostic,
    Index,
    InsightReport,
    LockWait,
    Metric,
    Section,
    Session,
    Setting,
    Statement,
    Table,
    Tablespace,
    UndoInterval,
    WaitEvent,
)
from sharpit.engine.collectors.oracle.limits import RowLimits
from sharpit.engine.collectors.oracle.queries import Row, Rows
from sharpit.engine.collectors.oracle.values import counter, exposed, text
from sharpit.engine.dbread import ReadBudget, datasource_status
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqla.readonly import ORACLE_LOST, oracle_code

DISCLAIMER = (
    "Explicit, bounded READ ONLY observations of pack-free Oracle dynamic performance and dictionary views, never "
    "application rows, AWR/ASH, or SQL Monitor. Collection is single-instance and not an atomic snapshot across V$ "
    "views. Pool checkout and network timeouts are separate from the cooperative 15-second read budget. No health "
    "score or drop-index verdict."
)
INSTANCE = "INSTANCE"
CONTAINER = "CONTAINER"
SCHEMA = "SELECTED_SCHEMA"
SCHEMA_QUOTA = "SCHEMA_QUOTA"
SESSION = "SESSION"
UNKNOWN = "UNKNOWN"
_MEASURED = ""  # stands for "container or instance", known once the session is

SECTIONS = (
    ("vital-signs", "Vital signs", _MEASURED),
    ("sessions", "Sessions", CONTAINER),
    ("statements", "Statements", SCHEMA),
    ("waits", "Waits", _MEASURED),
    ("tables", "Tables", SCHEMA),
    ("indexes", "Indexes", SCHEMA),
    ("storage", "Storage", CONTAINER),
    ("settings", "Settings", SESSION),
)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def grant_hint(view: str, *more: str) -> str:
    return (
        f"Least-privilege option: ask a DBA for GRANT READ ON {', '.join((view, *more))} TO <app_user> (on Amazon RDS: "
        f"EXEC rdsadmin.rdsadmin_util.grant_sys_object('{view.replace('SYS.', '')}', '<app_user>', 'READ')). "
        "SELECT_CATALOG_ROLE is a broader development-only shortcut."
    )


def metric(key: str, label: str, value: str | None, unit: str, scope: str, source: str) -> Metric:
    return {"id": key, "label": label, "value": value, "unit": unit, "scope": scope, "source": source}


@dataclass
class SectionState:
    """A section while it is read. Partial evidence keeps ``AVAILABLE`` and states its reasons.

    How a collector writes a section: it names the section in ``state.query``, which takes over that rows were cut and
    why, and fills the lists of ``State``. When ``Outcome.rows`` is None it sets ``skipped`` (denied, or not asked) or
    ``failed`` if nothing is left to show, and says with ``reason`` what is missing, with ``suggest`` what helps. If it
    says nothing, the section states why the statement was not read, so it never looks complete. ``collect_all`` counts
    the rows."""

    id: str
    title: str
    scope: str
    skipped: bool = False
    failed: bool = False
    truncated: bool = False
    row_count: int = 0
    reasons: list[str] = field(default_factory=lambda: [])
    unread: list[str] = field(default_factory=lambda: [])  # shown when the collector gives no reason itself
    hint: str | None = None

    def reason(self, message: str | None) -> None:
        if message and message not in self.reasons:
            self.reasons.append(message)

    def took(self, rows: Rows) -> None:
        """What a statement says about its rows: that there are more, or that the time ended before the last one."""
        self.truncated = self.truncated or rows.truncated
        self.reason(rows.reason)

    def suggest(self, hint: str) -> None:
        """The first hint stays."""
        self.hint = self.hint or hint


def section_dto(section: SectionState) -> Section:
    if section.failed:
        status = "FAILED"
    elif section.skipped:
        status = "SKIPPED"
    else:
        status = "AVAILABLE"
    return {
        "id": section.id,
        "title": section.title,
        "status": status,
        "reason": " ".join(section.reasons or dict.fromkeys(section.unread)) or None,
        "hint": section.hint,
        "scope": section.scope,
        "rowCount": section.row_count,
        "truncated": section.truncated,
    }


@dataclass(frozen=True)
class Outcome:
    """What one statement gave: its rows, or why there are none."""

    rows: Rows | None
    denied: bool = False
    reason: str | None = None


@dataclass
class State:
    """One read of one data source. A collector takes it, sends its statements through ``query`` and fills it in."""

    conn: Any
    budget: ReadBudget
    limits: RowLimits
    masker: Masker
    exposure: Exposure
    name: str
    context: Row  # the row of queries.SESSION_CONTEXT
    server_version: str | None = None
    server_banner: str | None = None
    started_at: int = field(default_factory=now_ms)
    lost: bool = False  # the connection is gone: nothing more is sent
    instance_number: str | None = None
    instance_name: str | None = None
    startup_time: str | None = None
    container_open_time: str | None = None
    rac_cluster: bool | None = None
    statistics_level: str = UNKNOWN
    timed: bool | None = None  # whether the server measures times; None is unknown
    one_clock: bool = False  # whether SYSDATE is known to tell the time of the views' own dates
    open_cursors_limit: str | None = None
    sections: dict[str, SectionState] = field(default_factory=lambda: {})
    capabilities: list[Capability] = field(default_factory=lambda: [])
    vital_signs: list[Metric] = field(default_factory=lambda: [])
    time_model: list[Metric] = field(default_factory=lambda: [])
    sessions: list[Session] = field(default_factory=lambda: [])
    lock_waits: list[LockWait] = field(default_factory=lambda: [])
    statements: list[Statement] = field(default_factory=lambda: [])
    wait_events: list[WaitEvent] = field(default_factory=lambda: [])
    tables: list[Table] = field(default_factory=lambda: [])
    indexes: list[Index] = field(default_factory=lambda: [])
    tablespaces: list[Tablespace] = field(default_factory=lambda: [])
    undo_intervals: list[UndoInterval] = field(default_factory=lambda: [])
    settings: list[Setting] = field(default_factory=lambda: [])

    def __post_init__(self) -> None:
        self.instance_number = self.text(self.context.get("instance_number"))
        self.instance_name = self.text(self.context.get("instance_name"))
        measured = CONTAINER if self.multitenant else INSTANCE
        self.sections = {key: SectionState(key, title, scope or measured) for key, title, scope in SECTIONS}

    @property
    def container_id(self) -> str | None:
        return counter(self.context.get("con_id"))

    @property
    def multitenant(self) -> bool:
        """Whether the ``V_$CON_*`` views apply: container 0 is a database without containers."""
        return self.container_id not in (None, "0")

    @property
    def current_schema(self) -> str | None:
        return _not_blank(self.context.get("current_schema"))

    @property
    def session_user(self) -> str | None:
        return _not_blank(self.context.get("session_user"))

    @property
    def owns_schema(self) -> bool:
        """Whether the ``USER_*`` views describe the selected schema: they always describe the login."""
        return self.current_schema is not None and self.current_schema == self.session_user

    def text(self, value: object) -> str | None:
        return text(value, self.masker)

    def exposed(self, key: str, value: object) -> str | None:
        return exposed(key, value, self.masker, self.exposure)

    def micros(self, value: object) -> str | None:
        """A time of the server in microseconds. A server that does not measure times reports 0: where that is so, or
        could be so, the time is unknown."""
        exact = None if self.timed is False else counter(value)
        return None if exact == "0" and self.timed is None else exact

    def is_lost(self, section: str) -> bool:
        """Whether the connection was lost before this section, which is then skipped."""
        if self.lost:
            self.sections[section].skipped = True
            self.sections[section].reason("Not queried after connection failure.")
        return self.lost

    def give_up(self, section: str, outcome: Outcome, *views: str) -> None:
        """End a section whose statement gave no rows; ``views`` are those a DBA can grant."""
        ended = self.sections[section]
        ended.skipped, ended.failed = outcome.denied, not outcome.denied
        ended.reason(outcome.reason)
        if outcome.denied and views:
            ended.suggest(grant_hint(*views))

    def query(self, section: str, source: str, sql: str, binds: Mapping[str, Any], cap: int, scope: str) -> Outcome:
        """Send one statement for a section; a refusal by the server is an outcome. An error without an Oracle code is
        raised: it is sharpit's own refusal or a defect, and says nothing about ``source``.

        SQLAlchemy gives the connection up for more codes than ``ORACLE_LOST`` names, and then refuses every statement
        with an error of its own. What was read before stays in the report."""
        outcome = self._ask(source, sql, binds, cap, scope)
        if outcome.rows is not None:
            self.sections[section].took(outcome.rows)
        elif outcome.reason:
            self.sections[section].unread.append(outcome.reason)
        return outcome

    def rows(self, section: str, source: str, sql: str, binds: Mapping[str, Any], cap: int, scope: str) -> Rows | None:
        """Read a supplementary view: a failure adds its reason and leaves the section standing."""
        outcome = self.query(section, source, sql, binds, cap, scope)
        self.sections[section].reason(outcome.reason)
        return outcome.rows

    def _ask(self, source: str, sql: str, binds: Mapping[str, Any], cap: int, scope: str) -> Outcome:
        if self.lost:
            return Outcome(None, reason="Skipped after connection failure.")
        if self.budget.exhausted():
            return self._unread(source, scope, Outcome(None, reason=queries.out_of_time(source)))
        try:
            rows = queries.read(self.conn, sql, binds, cap, self.budget)
        except Exception as exc:
            code = oracle_code(exc)
            self.lost = code in ORACLE_LOST or self.conn.invalidated
            if not code and not self.lost:
                raise
            reason = queries.CONNECTION_LOST if self.lost else queries.reason_of(exc, source)
            return self._unread(source, scope, Outcome(None, code in queries.DENIED, reason))
        self.record_capability(source, scope, "READABLE", rows.reason)
        return Outcome(rows)

    def _unread(self, source: str, scope: str, outcome: Outcome) -> Outcome:
        self.record_capability(source, scope, "DENIED" if outcome.denied else "UNAVAILABLE", outcome.reason)
        return outcome

    def record_capability(self, source: str, scope: str, readability: str, reason: str | None) -> None:
        entry: Capability = {
            "id": source.lower().replace("sys.", ""),
            "source": source,
            "scope": scope,
            "readability": readability,
            "collection": UNKNOWN,  # data_source fills it in: a view states the level, and is read itself
            "reason": reason,
        }
        for index, known in enumerate(self.capabilities):
            if known["source"] == source:
                if readability == "READABLE" and known["readability"] == "DENIED":
                    self.capabilities[index] = entry
                return
        self.capabilities.append(entry)


def _not_blank(value: object) -> str | None:
    return str(value) if value is not None and str(value).strip() else None


def data_source(state: State) -> DataSource:
    """The report's entry for a finished read; it owns its lists. ``changes`` come from a comparison of two reads."""
    sections = [section_dto(section) for section in state.sections.values()]
    truncated = any(section["truncated"] for section in sections)
    collection = {UNKNOWN: UNKNOWN, "BASIC": "DISABLED"}.get(state.statistics_level, "ENABLED")
    return {
        "name": state.name,
        "schemaName": state.exposed("oracle.schema", state.current_schema),
        "sessionUser": state.exposed("oracle.account", state.session_user),
        "containerName": state.text(state.context.get("con_name")),
        "containerId": state.container_id,
        "instanceName": state.instance_name,
        "instanceNumber": state.instance_number,
        "databaseName": state.text(state.context.get("db_name")),
        "databaseRole": state.text(state.context.get("database_role")),
        "serviceName": state.exposed("oracle.service", state.context.get("service_name")),
        "serverVersion": state.server_version,
        "serverBanner": state.server_banner,
        "statisticsLevel": state.statistics_level,
        "racCluster": state.rac_cluster,
        "probeSid": counter(state.context.get("sid")),
        "status": datasource_status(sections, truncated or state.lost),
        "message": None,
        "readStartedAt": state.started_at,
        "readAt": now_ms(),
        "capabilities": [{**known, "collection": collection} for known in state.capabilities],
        "sections": sections,
        "vitalSigns": list(state.vital_signs),
        "timeModel": list(state.time_model),
        "sessions": list(state.sessions),
        "lockWaits": list(state.lock_waits),
        "statements": list(state.statements),
        "waitEvents": state.wait_events[: state.limits.max_waits],
        "tables": list(state.tables),
        "indexes": list(state.indexes),
        "tablespaces": list(state.tablespaces),
        "undoIntervals": list(state.undo_intervals),
        "settings": list(state.settings),
        "changes": [],
        "truncated": truncated,
    }


def empty_data_source(name: str, message: str) -> DataSource:
    """The report's entry for a data source that could not be read."""
    policy = Exposure.MASKED
    unread = data_source(State(None, ReadBudget(0.0), RowLimits(), Masker(policy, True), policy, name, {}))
    nothing: DataSource = {**unread, "sections": [], "statisticsLevel": None, "readStartedAt": None}
    return {**nothing, "status": "ERROR", "message": message}


def insight_report(
    status: str,
    message: str | None,
    *,
    read_started_at: int | None = None,
    read_at: int | None = None,
    data_sources: Sequence[DataSource] = (),
    diagnostics: Sequence[Diagnostic] = (),
    limitations: Sequence[str] = (),
) -> InsightReport:
    return {
        "localOnly": True,
        "disclaimer": DISCLAIMER,
        "status": status,
        "message": message,
        "readStartedAt": read_started_at,
        "readAt": read_at,
        "dataSourcesRead": sum(source["status"] != "ERROR" for source in data_sources),
        "dataSources": list(data_sources),
        "diagnostics": list(diagnostics),
        "limitations": list(limitations),
        "truncated": any(source["truncated"] for source in data_sources),
    }
