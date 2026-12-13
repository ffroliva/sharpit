"""A section that could not be read says so with a masked reason; the lock-wait SQL is valid on MySQL and MariaDB."""

from __future__ import annotations

import pytest
from tests.engine.collectors.mysql.fakes import FakeMySqlConnection

from sharpit.engine.collectors.mysql.limits import ReadBudget, RowLimits
from sharpit.engine.collectors.mysql.sections import DataSourceData, collect_all
from sharpit.engine.collectors.mysql.service import _datasource
from sharpit.engine.masking import Exposure, Masker

MASKED = Masker(Exposure.MASKED, True)
PASSWORD = "hunter2-secret-pw"
SECRET_ERROR = f"could not read: mysql://app:{PASSWORD}@db:3306/app"
DENIED = "The connected account cannot read this source; check table-specific SELECT or optional PROCESS."
TIMED_OUT = "Time budget or server SELECT/metadata-lock timeout reached; missing rows are unknown."
LOST = "The database connection became unusable; missing rows are unknown."
UNREADABLE = "The source could not be read on this server. No raw database error or SQL is exposed."
LOCK_WAIT = {
    "waiting_trx_id": "421",
    "waiting_pid": 12,
    "waiting_query": "UPDATE t SET v = 1 WHERE id = 1",
    "blocking_trx_id": "420",
    "blocking_pid": 11,
    "blocking_query": None,
}


def _collect(conn: FakeMySqlConnection) -> DataSourceData:
    return collect_all(conn, MASKED, RowLimits(), ReadBudget.start(15.0), DataSourceData("primary"))


def _section(data: DataSourceData, section_id: str) -> dict[str, object]:
    return next((s for s in data.sections if s["id"] == section_id), {})


def test_failed_section_is_failed() -> None:
    conn = FakeMySqlConnection().fail("ROW_LOCKS", SECRET_ERROR).fail("METADATA_LOCKS", SECRET_ERROR)
    data = _collect(conn)
    assert _section(data, "lock-waits").get("status") == "FAILED"


@pytest.mark.parametrize("kind", ["ROW_LOCKS", "REPLICATION"])
def test_failed_section_reason_says_why(kind: str) -> None:
    conn = FakeMySqlConnection().fail(kind, SECRET_ERROR)
    if kind == "ROW_LOCKS":
        conn.fail("METADATA_LOCKS", SECRET_ERROR)
    data = _collect(conn)
    assert any(UNREADABLE in str(s["reason"]) for s in data.sections)


class _WrappedError(Exception):
    """The shape SQLAlchemy raises: the driver's error, with its code, under ``orig``."""

    def __init__(self, code: int | None, sqlstate: str | None = None) -> None:
        super().__init__("[SQL: SELECT vendor_secret] command denied to user 'app'@'10.0.0.1'")
        self.orig = Exception(code, "vendor_secret")
        self.orig.sqlstate = sqlstate  # type: ignore[attr-defined]


# ported: MySqlQueryTests.errorsNeverExposeVendorMessages
@pytest.mark.parametrize(
    ("code", "sqlstate", "expected"),
    [
        (1142, None, DENIED),
        (1227, None, DENIED),
        (1044, None, DENIED),
        (3024, None, TIMED_OUT),
        (1969, None, TIMED_OUT),
        (1205, None, TIMED_OUT),
        (None, "HYT00", TIMED_OUT),
        (2006, None, LOST),
        (2013, None, LOST),
        (None, "08001", LOST),
        (1064, "42000", UNREADABLE),
    ],
)
def test_reason_is_a_fixed_sentence(code: int | None, sqlstate: str | None, expected: str) -> None:
    conn = FakeMySqlConnection()
    for kind in ("ROW_LOCKS", "METADATA_LOCKS", "INNODB_METRICS", "STATUS_PFS"):
        conn.fail(kind, _WrappedError(code, sqlstate))
    data = _collect(conn)
    assert expected in str(_section(data, "lock-waits")["reason"])
    assert expected in str(_section(data, "innodb")["reason"])
    output = str((data.sections, data.diagnostics))
    assert "vendor_secret" not in output


def test_failed_metrics_is_an_error_diagnostic() -> None:
    data = _collect(FakeMySqlConnection().fail("STATUS_PFS", SECRET_ERROR).fail("STATUS", SECRET_ERROR))
    assert any(d["source"] == "primary/metrics" and d["level"] == "ERROR" for d in data.diagnostics)


def test_failed_vital_signs_make_data_source_partial() -> None:
    data = _collect(FakeMySqlConnection().fail("STATUS_PFS", SECRET_ERROR).fail("STATUS", SECRET_ERROR))
    report = _datasource(data.name, data, [])
    assert report["status"] == "PARTIAL"
    assert next(s for s in report["sections"] if s["id"] == "vital-signs")["status"] == "FAILED"


def test_innodb_query_denial_preserves_status_metrics_and_is_partial() -> None:
    data = _collect(FakeMySqlConnection().fail("INNODB_METRICS", SECRET_ERROR))
    report = _datasource(data.name, data, [])
    innodb = report.get("innodb", [])
    assert any(metric["id"] == "Innodb_row_lock_time" for metric in innodb)
    assert report["status"] == "PARTIAL"
    assert _section(data, "innodb").get("status") == "AVAILABLE"
    assert PASSWORD not in str(report)


def test_denied_replication_coordinator_does_not_certify_zero_errors() -> None:
    conn = (
        FakeMySqlConnection()
        .with_rows("REPLICATION_RECEIVER", {"channel": "fixture", "state": "ON", "error": "0"})
        .with_rows("REPLICATION_APPLIER", {"channel": "fixture", "state": "ON"})
        .with_rows("REPLICATION_WORKER", {"channel": "fixture", "workers": "1", "errors": "0", "error": "0"})
        .fail("REPLICATION_COORDINATOR", "Access denied for replication_applier_status_by_coordinator")
    )
    data = _collect(conn)
    channel = next(iter(data.replication_channels), {})
    assert channel.get("receiverState") == "ON"
    assert channel.get("lastErrorNumber") is None
    assert "replication_applier_status_by_coordinator" in str(_section(data, "replication-channels")["reason"])


def test_denied_replication_appliers_keep_receiver_and_worker_observations() -> None:
    conn = (
        FakeMySqlConnection()
        .with_rows("REPLICATION_RECEIVER", {"channel": "fixture", "state": "ON", "error": "0"})
        .with_rows("REPLICATION_COORDINATOR", {"channel": "fixture", "error": "0"})
        .with_rows(
            "REPLICATION_WORKER",
            {"channel": "fixture", "workers": "9007199254740993", "errors": "2", "error": "1062"},
        )
        .fail("REPLICATION_APPLIER", "Access denied for replication_applier_status")
    )
    data = _collect(conn)
    channel = next(iter(data.replication_channels), {})
    assert channel.get("receiverState") == "ON"
    assert channel.get("applierState") is None
    assert channel.get("workerCount") == "9007199254740993"
    assert channel.get("errorCount") == "2"
    assert channel.get("lastErrorNumber") == 1062
    assert "replication_applier_status" in str(_section(data, "replication-channels")["reason"])


@pytest.mark.parametrize("kind", ["INDEXES", "TABLES", "VARIABLES"])
def test_section_driver_error_dsn_password_masked(kind: str) -> None:
    data = _collect(FakeMySqlConnection().fail(kind, SECRET_ERROR))
    assert PASSWORD not in repr(data)


def test_replica_last_error_reads_as_mysql() -> None:
    """MySQL's ``#`` opens a comment: the replica's error text is read as the server's, which names no driver."""
    row = {"channel_name": "", "last_error_message": "Worker 1 failed\n[SQL: select 1 # password hunter2\nfrom t]"}
    data = _collect(FakeMySqlConnection().with_rows("REPLICATION", row))
    assert "hunter2" not in str(data.replication_channels[0]["lastErrorMessage"])


def test_replica_missing_last_error_stays_null() -> None:
    row = {"channel_name": "", "last_error_message": None}
    data = _collect(FakeMySqlConnection().with_rows("REPLICATION", row))
    assert data.replication_channels[0]["lastErrorMessage"] is None


@pytest.mark.parametrize("dialect", ["mysql", "mariadb"])
def test_lock_wait_rows_are_read(dialect: str) -> None:
    # The fake rejects an undeclared alias and a lock table the server does not have, as the server does.
    row = (
        {
            "requesting_thread": "10",
            "blocking_thread": "20",
            "schema_name": "app",
            "object_name": "orders",
            "index_name": "PRIMARY",
            "requested_mode": "X",
            "blocking_mode": "S",
        }
        if dialect == "mysql"
        else {
            "requesting_thread": "10",
            "blocking_thread": "20",
            "lock_table": "`app`.`orders`",
            "index_name": "PRIMARY",
            "requested_mode": "X",
            "blocking_mode": "S",
        }
    )
    data = _collect(FakeMySqlConnection(dialect).with_rows("ROW_LOCKS", row))
    assert len(data.lock_waits) == 1
