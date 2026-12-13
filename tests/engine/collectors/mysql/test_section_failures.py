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


@pytest.mark.parametrize(
    ("kind", "section_id"), [("ROW_LOCKS", "lock-waits"), ("REPLICATION", "replication-channels")]
)
def test_failed_section_is_failed(kind: str, section_id: str) -> None:
    conn = FakeMySqlConnection().fail(kind, SECRET_ERROR)
    if section_id == "lock-waits":
        conn.fail("METADATA_LOCKS", SECRET_ERROR)
    data = _collect(conn)
    assert _section(data, section_id).get("status") == "FAILED"


@pytest.mark.parametrize("kind", ["ROW_LOCKS", "REPLICATION"])
def test_failed_section_reason_says_why(kind: str) -> None:
    conn = FakeMySqlConnection().fail(kind, SECRET_ERROR)
    if kind == "ROW_LOCKS":
        conn.fail("METADATA_LOCKS", SECRET_ERROR)
    data = _collect(conn)
    assert any("could not read" in str(s["reason"]) for s in data.sections)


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
