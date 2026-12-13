"""Independent receiver, applier, coordinator and worker channel evidence."""

from __future__ import annotations

from typing import Any

from sharpit.engine.collectors.mysql.common import (
    DataSourceData,
    Dto,
    Row,
    counter,
    integer,
    reason,
    rows,
    section_dto,
)
from sharpit.engine.collectors.mysql.limits import RowLimits
from sharpit.engine.collectors.mysql.queries import (
    REPLICATION_APPLIER_SQL,
    REPLICATION_COORDINATOR_SQL,
    REPLICATION_RECEIVER_SQL,
    REPLICATION_WORKER_SQL,
)
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect, error_text

_STRICT = Masker(Exposure.MASKED, True)


def collect_replication(conn: Any, limits: RowLimits, data: DataSourceData, masker: Masker = _STRICT) -> Dto:
    limit = limits.max_replication_channels
    is_mariadb = bool(data.capabilities.get("isMariaDb"))
    reasons: list[str] = []
    readable = 0

    def read_source(source: str, sql: str) -> list[Row] | None:
        nonlocal readable
        try:
            result = rows(conn, sql, (limit + 1,))
        except Exception as exc:  # noqa: BLE001 - each source remains independently useful
            reasons.append(f"{source}: {reason(masker, exc)}")
            return None
        readable += 1
        return result

    receivers = None if is_mariadb else read_source("replication_connection_status", REPLICATION_RECEIVER_SQL)
    appliers = read_source("replication_applier_status", REPLICATION_APPLIER_SQL)
    coordinators = read_source("replication_applier_status_by_coordinator", REPLICATION_COORDINATOR_SQL)
    workers = read_source("replication_applier_status_by_worker", REPLICATION_WORKER_SQL)
    receiver_map = _by_channel(receivers)
    applier_map = _by_channel(appliers)
    coordinator_map = _by_channel(coordinators)
    worker_map = _by_channel(workers)
    names = sorted(receiver_map.keys() | applier_map.keys() | coordinator_map.keys() | worker_map.keys())
    truncated = len(names) > limit
    if truncated:
        data.truncated = True
        names = names[:limit]
    if is_mariadb and names:
        reasons.append(
            "MariaDB has no performance_schema.replication_connection_status: receiver (I/O thread) state and "
            "receiver errors are unknown, so no channel error is reported."
        )

    data.replication_channels = [
        _channel(
            name,
            receiver_map,
            applier_map,
            coordinator_map,
            worker_map,
            receivers,
            coordinators,
            workers,
            is_mariadb,
            masker,
        )
        for name in names
    ]
    status = "AVAILABLE" if readable else "FAILED"
    return section_dto(
        "replication-channels",
        status,
        " ".join(reasons) or None,
        rows=len(data.replication_channels),
        truncated=truncated,
    )


def _by_channel(source_rows: list[Row] | None) -> dict[str, Row]:
    return {
        str(row.get("channel", row.get("channel_name"))): row
        for row in source_rows or []
        if row.get("channel", row.get("channel_name")) is not None
    }


def _channel(
    channel_name: str,
    receiver_map: dict[str, Row],
    applier_map: dict[str, Row],
    coordinator_map: dict[str, Row],
    worker_map: dict[str, Row],
    receivers: list[Row] | None,
    coordinators: list[Row] | None,
    workers: list[Row] | None,
    is_mariadb: bool,
    masker: Masker,
) -> Dto:
    receiver = receiver_map.get(channel_name, {})
    applier = applier_map.get(channel_name, {})
    coordinator = coordinator_map.get(channel_name, {})
    worker = worker_map.get(channel_name, {})
    observed_errors = [
        number
        for number in (
            integer(receiver.get("error", receiver.get("last_error_number"))),
            integer(coordinator.get("error")),
            integer(worker.get("error")),
        )
        if number is not None and number >= 0
    ]
    last_error = max(observed_errors) if observed_errors else None
    zero_is_confirmed = not is_mariadb and receivers is not None and coordinators is not None and workers is not None
    if last_error == 0 and not zero_is_confirmed:
        last_error = None
    message = receiver.get("last_error_message")
    error_time = receiver.get("last_error_timestamp")  # a datetime once a real error exists
    return {
        "channel": channel_name,
        "receiverState": receiver.get("state", receiver.get("service_state")),
        "applierState": applier.get("state"),
        "workerCount": counter(worker.get("workers")),
        "errorCount": counter(worker.get("errors")),
        "lastErrorNumber": last_error,
        "channelName": channel_name,
        "serviceState": receiver.get("state", receiver.get("service_state")),
        "sourceUuid": receiver.get("source_uuid"),
        "lastErrorMessage": None
        if message is None
        else error_text(masker, message, dialect=Dialect.MYSQL_FAMILY, known=True),
        "lastErrorTimestamp": None if error_time is None else str(error_time),
    }
