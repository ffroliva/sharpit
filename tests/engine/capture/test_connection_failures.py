"""A failed connection checkout in the journal and the request timeline (BootUI ``ConnectionFailurePayload``)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo, internal  # noqa: E402
from sharpit.engine.capture.journal import _flat  # noqa: E402  # pyright: ignore[reportPrivateUsage]
from sharpit.engine.capture.request_journal import timeline  # noqa: E402
from sharpit.engine.masking import Exposure, Masker  # noqa: E402
from sharpit.engine.sqla import connections, leases  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

PASSWORD, USER, HOST = "zq-password-canary-77", "zq-user-canary", "zq-host-canary.internal"


class DriverError(sa.exc.DBAPIError):
    """Only its attributes matter: an error that carries what a driver error may."""

    def __init__(self, cause: BaseException | None = None, **attributes: object) -> None:
        Exception.__init__(self, f"password authentication failed for {USER} at {HOST}")
        self.orig = cause
        for name, value in attributes.items():
            setattr(self, name, value)


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _install(engine: Any) -> Any:
    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        runtime_journal_sources=("connection", "sql"),
    )
    handle.engine = engine
    return handle


def _records(handle: Any) -> tuple[dict[str, Any], ...]:
    return handle.context.capture.journal.records("connection")


def _unreachable(tmp_path: Path) -> Any:
    return _install(sa.create_engine(f"sqlite:///{tmp_path / 'missing' / 'x.db'}"))


# ported: ConnectionFailureCaptureTests.rethrowsIdenticalThrowableRecordsOnceWithoutMessageOrCredentialsAndExtractsNestedSqlState  # noqa: E501
def test_a_failed_connect_is_journaled_once_with_its_class_and_request(tmp_path: Path):
    handle = _unreachable(tmp_path)
    token = REQUEST.set(RequestInfo("0123456789abcdef", handle.context.context_id, "GET", "/x", None, 0, None))
    try:
        with pytest.raises(sa.exc.OperationalError):
            handle.engine.connect()
    finally:
        REQUEST.reset(token)
    records = _records(handle)
    assert len(records) == 1
    record = {k: v for k, v in records[0].items() if k not in {"epochMillis", "thread", "traceId"}}
    assert record == {
        "source": "connection",
        "durationNanos": 0,
        "requestId": "0123456789abcdef",
        "failedOrSlow": True,
        "dataSource": handle.context.capture.engine_registry.name_of_pool(handle.engine.pool),
        "poolNumber": leases.marks_of(handle.engine.pool).number,
        "waitNanos": None,  # not observable: never reported as no wait
        "failed": True,
        "exceptionClass": "sqlalchemy.exc.OperationalError",
        "sqlState": None,
    }


def test_a_failed_connect_never_stores_the_message_the_host_or_the_credentials():
    sqlite3 = pytest.importorskip("sqlite3")

    def refuse() -> Any:
        raise sqlite3.OperationalError(f"password {PASSWORD} refused for {USER} at {HOST}")

    handle = _install(sa.create_engine("sqlite://", creator=refuse))
    with pytest.raises(sa.exc.OperationalError, match=PASSWORD):
        handle.engine.connect()
    text = json.dumps(_records(handle))
    assert "OperationalError" in text
    assert [canary for canary in (PASSWORD, USER, HOST, "refused") if canary in text] == []


# ported: ConnectionFailureCaptureTests.sinkErrorNeverReplacesApplicationThrowableAndGuardSuppressesBootUiOwnCheckouts
def test_only_the_applications_own_failed_connect_is_journaled(tmp_path: Path):
    handle = _unreachable(tmp_path)
    with internal(), pytest.raises(sa.exc.OperationalError):
        handle.engine.connect()
    own = len(_records(handle))
    with pytest.raises(sa.exc.OperationalError):
        handle.engine.connect()
    assert (own, len(_records(handle))) == (0, 1)


def test_a_journal_error_never_replaces_the_applications_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    handle = _unreachable(tmp_path)
    offered: list[object] = []

    def explode(*args: object, **_: object) -> bool:
        offered.append(args)
        raise RuntimeError("journal")

    monkeypatch.setattr(handle.context.capture.journal, "offer_flat", explode)
    with pytest.raises(sa.exc.OperationalError):
        handle.engine.connect()
    assert len(offered) == 1


def test_a_failed_pre_ping_that_reconnects_is_not_a_failed_checkout(tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'p.db'}"
    handle = _install(sa.create_engine(url, pool_pre_ping=True))
    with handle.engine.connect() as conn:
        driver = conn.connection.dbapi_connection
    driver.close()  # the server went away: the next pre-ping fails and the pool reconnects
    with handle.engine.connect() as conn:
        assert conn.connection.dbapi_connection is not driver
    assert [r.get("failed", False) for r in _records(handle)] == [False, False]
    missing = sa.create_engine(f"sqlite:///{tmp_path / 'missing' / 'x.db'}")
    with pytest.raises(sa.exc.OperationalError):
        missing.connect()
    assert [r.get("failed", False) for r in _records(handle)] == [False, False, True]  # the control: a real failure


@pytest.mark.parametrize(("is_pre_ping", "offered"), [(True, 0), (False, 1)])
def test_a_pre_ping_error_that_names_its_engine_is_not_a_failed_checkout(is_pre_ping: bool, offered: int):
    """SQLAlchemy 2.0 and 2.1 give a pre-ping error no engine; the flag alone must be enough."""
    handle = _install(sa.create_engine("sqlite://"))
    error = DriverError()
    connections.failed(
        SimpleNamespace(
            engine=handle.engine, is_pre_ping=is_pre_ping, sqlalchemy_exception=error, original_exception=error
        )
    )
    assert len(_records(handle)) == offered


def test_a_failed_statement_is_not_a_failed_checkout(tmp_path: Path):
    handle = _install(sa.create_engine(f"sqlite:///{tmp_path / 's.db'}"))
    statement = sa.text("select * from missing")
    with handle.engine.connect() as conn, pytest.raises(sa.exc.OperationalError):
        conn.execute(statement)
    assert [r.get("failed", False) for r in _records(handle)] == [False]


# ported: ConnectionFailureCaptureTests.sanitizesMalformedSqlStateValues
@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ("08001", "08001"), ("HY000", "HY000"), (" 28P01 ", "28P01"), ("08", "08"), ("0", None), ("080011", None),
        ("08-01", None), ("", None), (None, None), (28000, None), ("０８００１", None),
    ],
)  # fmt: skip
def test_only_a_well_formed_sql_state_is_kept(raw: object, kept: str | None):
    assert connections.sql_state(DriverError(sqlstate=raw)) == kept


def test_the_sql_state_is_found_on_the_wrapped_driver_error_or_a_cause():
    psycopg2_error = DriverError(pgcode="57P03")
    chained = DriverError()
    chained.__cause__ = DriverError(sqlstate="28P01")
    assert connections.sql_state(DriverError(psycopg2_error)) == "57P03"
    assert connections.sql_state(DriverError(chained)) == "28P01"


def test_an_unrelated_error_being_handled_gives_no_sql_state():
    """Python links whatever error was being handled as ``__context__``; BootUI follows causes only."""
    refused = DriverError()
    refused.__context__ = DriverError(sqlstate="23505")
    assert connections.sql_state(refused) is None
    refused.__cause__ = DriverError(sqlstate="08001")
    assert connections.sql_state(refused) == "08001"


def test_a_cycle_of_causes_ends_without_a_sql_state():
    first, second = DriverError(), DriverError()
    first.__cause__, second.__cause__ = second, first
    second.orig = DriverError(sqlstate="08006")
    assert connections.sql_state(first) == "08006"
    second.orig = None
    assert connections.sql_state(first) is None


def _item(**fields: object) -> dict[str, Any] | None:
    event = {"source": "connection", "epochMillis": 1_005, "durationNanos": 0, "failed": True, "waitNanos": None}
    return timeline.timeline_item({**event, **fields}, 1_000, Masker(Exposure.MASKED, True))


@pytest.mark.parametrize(
    ("fields", "label", "detail"),
    [
        (
            {"dataSource": "primary", "exceptionClass": "sqlalchemy.exc.OperationalError", "sqlState": "28P01"},
            "Connection checkout failed from primary",
            "checkout failed (sqlalchemy.exc.OperationalError, SQLState 28P01)",
        ),
        (
            {"exceptionClass": "sqlalchemy.exc.OperationalError"},
            "Connection checkout failed",
            "checkout failed (sqlalchemy.exc.OperationalError)",
        ),
        ({}, "Connection checkout failed", "checkout failed"),
    ],
    ids=["sql-state", "class-only", "bare"],
)
def test_the_request_timeline_shows_a_failed_checkout_without_inventing_its_wait(
    fields: dict[str, object], label: str, detail: str
):
    item = _item(**fields)
    assert item is not None
    assert (item["label"], item["detail"]) == (label, detail)
    assert (item["severity"], item["durationMicros"], item["offsetMillis"]) == ("ERROR", None, 5)


@pytest.mark.parametrize("request_id", [None, "0123456789abcdef"])
def test_a_connection_event_is_charged_what_the_flat_walk_charges(
    request_id: str | None, monkeypatch: pytest.MonkeyPatch
):
    """The producer sizes the event itself (no walk per release): it must equal the journal's own walk."""
    handle = _install(sa.create_engine("sqlite://"))
    offered: list[tuple[Any, ...]] = []
    monkeypatch.setattr(handle.context.capture.journal, "offer_flat", lambda *args, **_: offered.append(args))
    token = REQUEST.set(
        None if request_id is None else RequestInfo(request_id, handle.context.context_id, "GET", "/x", None, 0, None)
    )
    try:
        with handle.engine.connect():
            pass
    finally:
        REQUEST.reset(token)
    assert len(offered) == 1
    assert offered[0][1:] == (_flat(offered[0][0])[1],)
