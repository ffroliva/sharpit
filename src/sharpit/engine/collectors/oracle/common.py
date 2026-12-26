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
from sharpit.engine.dbread import ReadBudget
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


@dataclass
class SectionState:
    """A section while it is read. Partial evidence keeps ``AVAILABLE`` and states its reasons."""

    id: str
    title: str
    scope: str
    skipped: bool = False
    failed: bool = False
    truncated: bool = False
    row_count: int = 0
    reasons: list[str] = field(default_factory=lambda: [])
    hint: str | None = None

    def reason(self, message: str | None) -> None:
        if message and message not in self.reasons:
            self.reasons.append(message)

    def took(self, rows: Rows) -> None:
        """What a statement says about its rows."""

    def suggest(self, hint: str) -> None:
        """The first hint stays."""
        self.hint = self.hint or hint


def section_dto(section: SectionState) -> Section:
    return {
        "id": section.id,
        "title": section.title,
        "status": "FAILED" if section.failed else "SKIPPED" if section.skipped else "AVAILABLE",
        "reason": " ".join(section.reasons) or None,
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

    def query(self, source: str, sql: str, binds: Mapping[str, Any], cap: int, scope: str) -> Outcome:
        """Send one statement; a refusal by the server is an outcome. An error without an Oracle code is raised: it is
        sharpit's own refusal or a defect, and says nothing about ``source``."""
        if self.lost:
            return Outcome(None, reason="Skipped after connection failure.")
        if self.budget.exhausted():
            return self._unread(source, scope, Outcome(None, reason=queries.out_of_time(source)))
        try:
            rows = queries.read(self.conn, sql, binds, cap, self.budget)
        except Exception as exc:
            code = oracle_code(exc)
            if not code:
                raise
            self.lost = code in ORACLE_LOST
            return self._unread(source, scope, Outcome(None, code in queries.DENIED, queries.reason_of(exc, source)))
        self._capability(source, scope, "READABLE", rows.reason)
        return Outcome(rows)

    def _unread(self, source: str, scope: str, outcome: Outcome) -> Outcome:
        self._capability(source, scope, "DENIED" if outcome.denied else "UNAVAILABLE", outcome.reason)
        return outcome

    def _capability(self, source: str, scope: str, readability: str, reason: str | None) -> None:
        if any(known["source"] == source for known in self.capabilities):
            return
        levels = {UNKNOWN: UNKNOWN, "BASIC": "DISABLED"}
        self.capabilities.append(
            {
                "id": source.lower().replace("sys.", ""),
                "source": source,
                "scope": scope,
                "readability": readability,
                "collection": levels.get(self.statistics_level, "ENABLED"),
                "reason": reason,
            }
        )


def _not_blank(value: object) -> str | None:
    return str(value) if value is not None and str(value).strip() else None


def _status(sections: list[Section], lost: bool) -> str:
    if not any(section["status"] == "AVAILABLE" for section in sections):
        return "ERROR"
    complete = all(s["status"] == "AVAILABLE" and s["reason"] is None and not s["truncated"] for s in sections)
    return "READ" if complete and not lost else "PARTIAL"


def data_source(state: State) -> DataSource:
    """The report's entry for a finished read; it owns its lists. ``changes`` come from a comparison of two reads."""
    sections = [section_dto(section) for section in state.sections.values()]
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
        "status": _status(sections, state.lost),
        "message": None,
        "readStartedAt": state.started_at,
        "readAt": now_ms(),
        "capabilities": list(state.capabilities),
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
        "truncated": any(section["truncated"] for section in sections),
    }


def empty_data_source(name: str, message: str) -> DataSource:
    """The report's entry for a data source that could not be read."""
    return {
        "name": name,
        "schemaName": None,
        "sessionUser": None,
        "containerName": None,
        "containerId": None,
        "instanceName": None,
        "instanceNumber": None,
        "databaseName": None,
        "databaseRole": None,
        "serviceName": None,
        "serverVersion": None,
        "serverBanner": None,
        "statisticsLevel": None,
        "racCluster": None,
        "probeSid": None,
        "status": "ERROR",
        "message": message,
        "readStartedAt": None,
        "readAt": now_ms(),
        "capabilities": [],
        "sections": [],
        "vitalSigns": [],
        "timeModel": [],
        "sessions": [],
        "lockWaits": [],
        "statements": [],
        "waitEvents": [],
        "tables": [],
        "indexes": [],
        "tablespaces": [],
        "undoIntervals": [],
        "settings": [],
        "changes": [],
        "truncated": False,
    }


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
